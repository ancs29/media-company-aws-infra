from aws_cdk import (
    DefaultStackSynthesizer,
    Fn,
    Stack,
    aws_iam as iam,
    aws_s3 as s3,
    aws_s3_assets as s3_assets,
    aws_s3_deployment as s3_deployment,
    aws_glue as glue,
    aws_lakeformation as lakeformation
)
from constructs import Construct

from config import EnvConfig

class DataStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, config: EnvConfig, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        def bucket(construct_id: str, purpose: str, **bucket_kwargs) -> s3.Bucket:
            return s3.Bucket(
                self, construct_id,
                bucket_name_prefix=config.resource_name(purpose),
                bucket_namespace=s3.BucketNamespace.ACCOUNT_REGIONAL,
                **bucket_kwargs
            )

        self.bronze_s3 = bucket("BronzeS3", "bronze")
        self.silver_s3 = bucket("SilverS3", "silver")
        self.gold_s3 = bucket("GoldS3", "gold")
        self.landing_s3 = bucket("LandingS3", "landing")
        self.scripts_s3 = bucket("ScriptsS3", "scripts")

        # Glue scripts: CDK zips infra/glue/ into its bootstrap assets bucket at synth, and
        # at deploy time a CDK helper Lambda copies the zip, unzips it and syncs the files
        # into the scripts bucket, deleting scripts no longer in infra/glue/ (prune).
        glue_scripts = s3_assets.Asset(self, "GlueScriptsAsset", path="glue")

        # Passed with without_policy_updates() so CDK cannot add its broader default grants.
        # No log permissions: the helper reports failures back to CloudFormation directly.
        scripts_deployment_role = iam.Role(
            self, "GlueScriptsDeploymentRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"), # pyright: ignore[reportArgumentType]
            inline_policies={"DeployGlueScripts": iam.PolicyDocument(statements=[
                # Download this deployment's zip only
                iam.PolicyStatement(
                    actions=["s3:GetObject"],
                    resources=[glue_scripts.bucket.arn_for_objects(glue_scripts.s3_object_key)]
                ),
                # Sync: list what is there, upload new or changed scripts, delete removed ones
                iam.PolicyStatement(actions=["s3:ListBucket"], resources=[self.scripts_s3.bucket_arn]),
                iam.PolicyStatement(
                    actions=["s3:PutObject", "s3:DeleteObject"],
                    resources=[self.scripts_s3.arn_for_objects("*")]
                )
            ])}
        )

        s3_deployment.BucketDeployment(
            self, "GlueScriptsDeployment",
            sources=[s3_deployment.Source.bucket(glue_scripts.bucket, glue_scripts.s3_object_key)],
            destination_bucket=self.scripts_s3,
            role=scripts_deployment_role.without_policy_updates()
        )

        # --- Lake Formation ---------------------------------------------------------------
        # Bronze, silver and gold are governed by Lake Formation: their tables are reached
        # only through Lake Formation grants (Glue jobs in ProcessingStack, BI analysts in
        # BIStack). Landing holds raw files, not tables, so it stays on plain IAM.

        # CloudFormation creates Lake Formation grants (here and in later stacks) with the
        # CDK deploy (cfn-exec) role, and only Lake Formation admins can grant. APPEND keeps
        # any existing admins. Full table access lets the Glue jobs (Spark) read and write
        # whole tables with Lake Formation credentials.
        synthesizer = self.synthesizer
        assert isinstance(synthesizer, DefaultStackSynthesizer)
        lakeformation.CfnDataLakeSettings(
            self, "DataLakeSettings",
            mutation_type="APPEND",
            admins=[lakeformation.CfnDataLakeSettings.DataLakePrincipalProperty(
                data_lake_principal_identifier=Fn.sub(synthesizer.cloud_formation_execution_role_arn)
            )],
            allow_full_table_external_data_access=True
        )

        def governed_database(layer: str, bucket: s3.Bucket) -> glue.Database:
            label = layer.capitalize()
            database = glue.Database(
                self, f"{label}Database",
                database_name=config.resource_name(layer, sep="_"),
                location_uri=bucket.s3_url_for_object()
            )
            # No IAMAllowedPrincipals grant on new tables, which would let plain IAM
            # permissions bypass Lake Formation's grants
            database.node.default_child.add_property_override( # pyright: ignore[reportOptionalMemberAccess, reportAttributeAccessIssue]
                "DatabaseInput.CreateTableDefaultPermissions", []
            )

            # Lake Formation assumes this role to hand out temporary S3 credentials for the
            # bucket, narrowed to what each principal was granted: read-only for SELECT,
            # read/write/delete for ALL (the Glue jobs). Delete lets the jobs remove data
            # files, e.g. expiring the snapshots left behind by idempotent partition overwrites.
            location_role = iam.Role(
                self, f"{label}LocationRole",
                assumed_by=iam.ServicePrincipal("lakeformation.amazonaws.com"), # pyright: ignore[reportArgumentType]
                inline_policies={f"ReadWrite{label}": iam.PolicyDocument(statements=[
                    iam.PolicyStatement(actions=["s3:ListBucket"], resources=[bucket.bucket_arn]),
                    iam.PolicyStatement(
                        actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                        resources=[bucket.arn_for_objects("*")]
                    )
                ])}
            )

            # Registration without hybrid access mode: access to the tables comes only from
            # Lake Formation grants
            lakeformation.CfnResource(
                self, f"{label}Location",
                resource_arn=bucket.bucket_arn,
                use_service_linked_role=False,
                role_arn=location_role.role_arn
            )
            return database

        self.bronze_database = governed_database("bronze", self.bronze_s3)
        self.silver_database = governed_database("silver", self.silver_s3)
        self.gold_database = governed_database("gold", self.gold_s3)

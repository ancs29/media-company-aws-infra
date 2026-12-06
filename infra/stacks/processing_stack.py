from aws_cdk import (
    ArnFormat,
    Stack,
    aws_ec2 as ec2,
    aws_glue as glue,
    aws_iam as iam,
    aws_lakeformation as lakeformation,
    aws_s3 as s3
)
from constructs import Construct

from config import EnvConfig

class ProcessingStack(Stack):

    def __init__(
        self, scope: Construct, construct_id: str,
        config: EnvConfig,
        vpc: ec2.IVpc,
        scripts: s3.IBucket,
        landing: s3.IBucket,
        bronze_database: glue.Database,
        silver_database: glue.Database,
        gold_database: glue.Database,
        **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Glue requires a self-referencing all-TCP ingress rule so Spark workers can talk to each other
        glue_sg = ec2.SecurityGroup(self, "GlueSG", vpc=vpc)
        glue_sg.add_ingress_rule(glue_sg, ec2.Port.all_tcp())

        def connection(construct_id: str, subnet_type: ec2.SubnetType) -> glue.Connection:
            return glue.Connection(
                self, construct_id,
                type=glue.ConnectionType.NETWORK,
                network=glue.ConnectionNetwork.vpc(vpc, subnet_type=subnet_type),
                security_groups=[glue_sg]
            )

        isolated_connection = connection("IsolatedConnection", ec2.SubnetType.PRIVATE_ISOLATED)
        egress_connection = connection("EgressConnection", ec2.SubnetType.PRIVATE_WITH_EGRESS)

        # --- IAM and Lake Formation: one explicit role per job -------------------------
        # Every permission each job has is listed below. Roles are passed to the jobs with
        # without_policy_updates(), so CDK cannot add anything on top (e.g. its automatic
        # script-read grant, which is why script access is written out here instead).
        #
        # Tables are Iceberg, in the Lake Formation-governed bronze/silver/gold databases
        # (DataStack). Jobs get coarse (whole-table) Lake Formation grants on every table of
        # a database: SELECT to read, ALL to write (Glue Spark jobs need ALL to write or
        # delete data). Lake Formation hands out the S3 credentials for those tables, so the
        # roles have no S3 access to those buckets. Write credentials include deletes, so
        # jobs can overwrite partitions idempotently and expire old snapshots. Glue checks
        # IAM as well as Lake Formation on catalog calls: tables are created outside these
        # jobs, so with no glue:CreateTable or glue:DeleteTable no job can create or drop one.

        def glue_catalog(database: glue.Database) -> list[str]:
            # Glue checks the catalog, database and table ARNs on every table call
            return [
                self.format_arn(service="glue", resource="catalog"),
                database.database_arn,
                self.format_arn(service="glue", resource="table", resource_name=f"{database.database_name}/*")
            ]

        def read_files(bucket: s3.IBucket) -> list[iam.PolicyStatement]:
            # Raw objects, not tables, so plain IAM: listing finds the dumps under a prefix
            return [
                iam.PolicyStatement(actions=["s3:ListBucket"], resources=[bucket.bucket_arn]),
                iam.PolicyStatement(actions=["s3:GetObject"], resources=[bucket.arn_for_objects("*")])
            ]

        def read_tables(database: glue.Database) -> iam.PolicyStatement:
            return iam.PolicyStatement(actions=["glue:GetDatabase", "glue:GetTable"], resources=glue_catalog(database))

        def write_tables(database: glue.Database) -> iam.PolicyStatement:
            # An Iceberg commit points the Glue table at its new metadata.json (UpdateTable).
            # IAM cannot tell a commit apart from a schema change: both are UpdateTable.
            return iam.PolicyStatement(
                actions=["glue:GetDatabase", "glue:GetTable", "glue:UpdateTable"],
                resources=glue_catalog(database)
            )

        def lake_formation_grants(construct_id: str, role: iam.Role, database: glue.Database, table_permissions: list[str]) -> None:
            principal = lakeformation.CfnPrincipalPermissions.DataLakePrincipalProperty(
                data_lake_principal_identifier=role.role_arn
            )
            lakeformation.CfnPrincipalPermissions(
                self, f"{construct_id}{database.node.id}Grant",
                principal=principal,
                resource=lakeformation.CfnPrincipalPermissions.ResourceProperty(
                    database=lakeformation.CfnPrincipalPermissions.DatabaseResourceProperty(
                        catalog_id=self.account,
                        name=database.database_name
                    )
                ),
                permissions=["DESCRIBE"],
                permissions_with_grant_option=[]
            )
            # Every table in the database, current and future
            lakeformation.CfnPrincipalPermissions(
                self, f"{construct_id}{database.node.id}TablesGrant",
                principal=principal,
                resource=lakeformation.CfnPrincipalPermissions.ResourceProperty(
                    table=lakeformation.CfnPrincipalPermissions.TableResourceProperty(
                        catalog_id=self.account,
                        database_name=database.database_name,
                        table_wildcard={}
                    )
                ),
                permissions=table_permissions,
                permissions_with_grant_option=[]
            )

        def job_runtime(name: str, connection: glue.Connection, subnet_type: ec2.SubnetType) -> list[iam.PolicyStatement]:
            # What every job needs to start and run, regardless of the data it touches
            return [
                # Its own script only
                iam.PolicyStatement(actions=["s3:GetObject"], resources=[scripts.arn_for_objects(f"{name}.py")]),
                # Its own VPC connection only
                iam.PolicyStatement(
                    actions=["glue:GetConnection"],
                    resources=[self.format_arn(service="glue", resource="catalog"), connection.connection_arn]
                ),
                # Glue creates ENIs in the connection's subnets with the job's role.
                # Describe calls do not support resource-level permissions.
                iam.PolicyStatement(
                    actions=[
                        "ec2:DescribeNetworkInterfaces",
                        "ec2:DescribeRouteTables",
                        "ec2:DescribeSecurityGroups",
                        "ec2:DescribeSubnets",
                        "ec2:DescribeVpcAttribute",
                        "ec2:DescribeVpcEndpoints"
                    ],
                    resources=["*"]
                ),
                iam.PolicyStatement(
                    actions=["ec2:CreateNetworkInterface"],
                    resources=[
                        self.format_arn(service="ec2", resource="network-interface", resource_name="*"),
                        self.format_arn(service="ec2", resource="security-group", resource_name=glue_sg.security_group_id),
                        *[
                            self.format_arn(service="ec2", resource="subnet", resource_name=subnet_id)
                            for subnet_id in vpc.select_subnets(subnet_type=subnet_type).subnet_ids
                        ]
                    ]
                ),
                iam.PolicyStatement(
                    actions=["ec2:DeleteNetworkInterface"],
                    resources=[self.format_arn(service="ec2", resource="network-interface", resource_name="*")]
                ),
                iam.PolicyStatement(
                    actions=["ec2:CreateTags", "ec2:DeleteTags"],
                    resources=[self.format_arn(service="ec2", resource="network-interface", resource_name="*")],
                    conditions={"ForAllValues:StringEquals": {"aws:TagKeys": ["aws-glue-service-resource"]}}
                ),
                # Driver/executor and continuous logs (enabled by default on the jobs)
                iam.PolicyStatement(
                    actions=["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                    resources=[self.format_arn(
                        service="logs", resource="log-group", resource_name="/aws-glue/jobs/*",
                        arn_format=ArnFormat.COLON_RESOURCE_NAME
                    )]
                ),
                # Job metrics (enabled by default on the jobs); PutMetricData has no
                # resource-level permissions, so it is limited to the Glue namespace instead
                iam.PolicyStatement(
                    actions=["cloudwatch:PutMetricData"],
                    resources=["*"],
                    conditions={"StringEquals": {"cloudwatch:namespace": "Glue"}}
                )
            ]

        # CONSTRAINT: `name` sets both the Glue job name and its script key (`<name>.py` in the scripts
        # bucket, deployed from infra/glue/). When adding a job, create infra/glue/<name>.py
        # with exactly the same name: synth won't catch a mismatch, the job only fails at run time.
        def job(
            construct_id: str, name: str,
            connection: glue.Connection, subnet_type: ec2.SubnetType,
            reads: tuple[glue.Database, ...] = (),
            writes: tuple[glue.Database, ...] = (),
            file_access: tuple[iam.PolicyStatement, ...] = ()
        ) -> glue.PySparkEtlJob:
            data_access = [
                *file_access,
                *[read_tables(database) for database in reads],
                *[write_tables(database) for database in writes],
                # Temporary S3 credentials for the granted tables (no resource-level support)
                iam.PolicyStatement(actions=["lakeformation:GetDataAccess"], resources=["*"])
            ]
            role = iam.Role(
                self, f"{construct_id}Role",
                assumed_by=iam.ServicePrincipal("glue.amazonaws.com"), # pyright: ignore[reportArgumentType]
                inline_policies={
                    "Runtime": iam.PolicyDocument(statements=job_runtime(name, connection, subnet_type)),
                    "DataAccess": iam.PolicyDocument(statements=data_access)
                }
            )
            for database in reads:
                lake_formation_grants(construct_id, role, database, ["SELECT"])
            for database in writes:
                lake_formation_grants(construct_id, role, database, ["ALL"])

            return glue.PySparkEtlJob(
                self, construct_id,
                job_name=config.resource_name(name),
                role=role.without_policy_updates(), # pyright: ignore[reportArgumentType]
                script=glue.Code.from_bucket(scripts, f"{name}.py"),
                glue_version=glue.GlueVersion.V6_0,
                connections=[connection]
            )

        isolated = ec2.SubnetType.PRIVATE_ISOLATED
        egress = ec2.SubnetType.PRIVATE_WITH_EGRESS

        # Exposed so OrchestrationStack can let Airflow run them
        self.jobs = [
            # Imaginary APIs (via NAT) -> bronze tables. Calling the API needs no IAM.
            job("ValidateApiJob", "validate_api", egress_connection, egress,
                writes=(bronze_database,)),
            # Raw (zipped) dumps in landing, unzipped in memory -> bronze tables
            job("ValidateJob", "validate", isolated_connection, isolated,
                writes=(bronze_database,), file_access=tuple(read_files(landing))),
            # Bronze tables -> silver tables
            job("CleanJob", "clean", isolated_connection, isolated,
                reads=(bronze_database,), writes=(silver_database,)),
            # Silver tables -> gold tables
            job("CurateJob", "curate", isolated_connection, isolated,
                reads=(silver_database,), writes=(gold_database,)),
            # Gold tables -> aggregated gold tables (writing covers reading gold)
            job("AggregateJob", "aggregate", isolated_connection, isolated,
                writes=(gold_database,))
        ]

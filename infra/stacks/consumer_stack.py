from aws_cdk import (
    Stack,
    aws_ec2 as ec2,
    aws_iam as iam,
    aws_redshift as redshift,
    aws_redshiftserverless as redshift_serverless
)
from constructs import Construct

from config import EnvConfig

# Prefix Redshift puts on Identity Center users and groups (e.g. role "AWSIDC:<group name>").
# The Redshift SQL setup (README) refers to the groups by this prefix.
IDC_NAMESPACE = "AWSIDC"

class ConsumerStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, config: EnvConfig, vpc: ec2.IVpc, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Gold is queried in place (external schema over the Glue gold database), not
        # loaded with COPY. The data stays in open formats in S3, readable by Athena/Spark
        # or any other engine, which avoids vendor lock-in, and there is no second copy in
        # Redshift storage to keep in sync with the lake.
        #
        # Trusted identity propagation: analysts sign in through Identity Center, and
        # Redshift passes their identity (with their groups) to Lake Formation, which
        # decides what of gold they see (grants are in BIStack). There is no IAM role for
        # data access: Lake Formation's grants to the Identity Center groups are the only
        # thing that gives access to gold.

        # Redshift uses this role to read the Identity Center instance and applications
        # when it maps users and groups. Kept for this purpose only, as AWS recommends.
        idc_instance_id = config.sso_instance_arn.split("/")[-1]
        idc_role = iam.Role(
            self, "RedshiftIdcRole",
            assumed_by=iam.ServicePrincipal("redshift-serverless.amazonaws.com"), # pyright: ignore[reportArgumentType]
            inline_policies={"ReadIdentityCenter": iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    actions=["sso:DescribeApplication", "sso:DescribeInstance"],
                    resources=[
                        config.sso_instance_arn,
                        f"arn:{self.partition}:sso::{self.account}:application/{idc_instance_id}/*"
                    ]
                )
            ])}
        )
        # sts:SetContext lets Redshift attach the analyst's identity to the session
        idc_role.assume_role_policy.add_statements( # pyright: ignore[reportOptionalMemberAccess]
            iam.PolicyStatement(
                actions=["sts:SetContext"],
                principals=[iam.ServicePrincipal("redshift-serverless.amazonaws.com")] # pyright: ignore[reportArgumentType]
            )
        )

        name = config.resource_name("warehouse")

        # Registers Redshift as an application in Identity Center. The Lake Formation
        # integration makes Redshift query Glue Data Catalog tables as the signed-in user,
        # so Lake Formation's grants to that user's groups apply.
        self.idc_application = redshift.CfnRedshiftIdcApplication(
            self, "RedshiftIdcApplication",
            redshift_idc_application_name=name,
            idc_display_name=name,
            idc_instance_arn=config.sso_instance_arn,
            iam_role_arn=idc_role.role_arn,
            identity_namespace=IDC_NAMESPACE,
            service_integrations=[redshift.CfnRedshiftIdcApplication.ServiceIntegrationsUnionProperty(
                lake_formation=[redshift.CfnRedshiftIdcApplication.LakeFormationScopeUnionProperty(
                    lake_formation_query=redshift.CfnRedshiftIdcApplication.LakeFormationQueryProperty(
                        authorization="Enabled"
                    )
                )]
            )]
        )

        redshift_sg = ec2.SecurityGroup(self, "RedshiftSG", vpc=vpc)

        namespace = redshift_serverless.CfnNamespace(
            self, "RedshiftNamespace",
            namespace_name=name,
            manage_admin_password=True,  # generated and rotated in Secrets Manager
            redshift_idc_application_arn=self.idc_application.attr_redshift_idc_application_arn
        )

        self.workgroup = redshift_serverless.CfnWorkgroup(
            self, "RedshiftWorkgroup",
            workgroup_name=name,
            namespace_name=namespace.attr_namespace_namespace_name,  # implies the namespace dependency
            subnet_ids=vpc.select_subnets(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED).subnet_ids,
            security_group_ids=[redshift_sg.security_group_id],
            publicly_accessible=False,
            # Route COPY/UNLOAD/Spectrum S3 traffic through the VPC (S3 gateway endpoint)
            enhanced_vpc_routing=True
        )

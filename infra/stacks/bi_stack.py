from aws_cdk import (
    Stack,
    aws_glue as glue,
    aws_iam as iam,
    aws_identitystore as identitystore,
    aws_lakeformation as lakeformation,
    aws_redshift as redshift,
    aws_redshiftserverless as redshift_serverless,
    aws_sso as sso
)
from constructs import Construct

from config import EnvConfig

# BI analyst regions: one Identity Center group and one set of Lake Formation grants each
BI_REGIONS = ("us", "eu", "apac")

class BIStack(Stack):
    """BI analyst access (Identity Center) and the analysts' Lake Formation grants on gold.

    Flow: analyst in group bi-<region> -> access portal -> Query Editor v2 -> Redshift
    (signed in as themselves through Identity Center) -> Lake Formation -> gold,
    filtered by the grants to the analyst's group.
    """

    def __init__(
        self, scope: Construct, construct_id: str,
        config: EnvConfig,
        gold_database: glue.Database,
        workgroup: redshift_serverless.CfnWorkgroup,
        redshift_idc_application: redshift.CfnRedshiftIdcApplication,
        **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Lake Formation itself (admins, gold's registration) is set up in DataStack. It is
        # assumed to be connected to Identity Center already
        # (CreateLakeFormationIdentityCenterConfiguration has no CloudFormation resource).

        # --- Identity Center: Query Editor v2 and the analysts' sign-in ---------------

        # Lets Query Editor v2 sign in to Redshift as the Identity Center user
        redshift.CfnQEV2IdcApplication(
            self, "QueryEditorIdcApplication",
            qev2_idc_application_name=config.resource_name("query-editor"),
            idc_display_name=config.resource_name("query-editor"),
            idc_instance_arn=config.sso_instance_arn
        )

        # The IAM role analysts get in the account. It only opens Query Editor v2 and
        # connects to the warehouse; it gives no data access (that is Lake Formation's
        # grants to the user's group). The actions are AWS's AmazonRedshiftQueryEditorV2NoSharing
        # managed policy, cut down to running queries: no saved queries, notebooks,
        # charts or sharing, and no Secrets Manager (Identity Center replaces stored
        # database credentials). One permission set for all regions: it is the same for each.
        owned_by_caller = "${aws:userid}"
        permission_set = sso.CfnPermissionSet(
            self, "AnalystsPermissionSet",
            instance_arn=config.sso_instance_arn,
            name=config.resource_name("analysts"),  # permission set names are at most 32 chars
            description="BI analysts: Query Editor v2 on the warehouse only",
            session_duration="PT8H",
            relay_state_type=f"https://{self.region}.console.aws.amazon.com/sqlworkbench/home",
            inline_policy=iam.PolicyDocument(statements=[
                # Find the warehouse and Query Editor v2's Identity Center application.
                # The list/describe calls do not support resource-level permissions.
                iam.PolicyStatement(
                    actions=[
                        "redshift:DescribeQev2IdcApplications",
                        "redshift-serverless:ListNamespaces",
                        "redshift-serverless:ListWorkgroups"
                    ],
                    resources=["*"]
                ),
                iam.PolicyStatement(
                    actions=["redshift-serverless:GetWorkgroup"],
                    resources=[workgroup.attr_workgroup_workgroup_arn]
                ),
                # Query Editor v2 session, editor tabs and running queries (no
                # resource-level permissions)
                iam.PolicyStatement(
                    actions=[
                        "sqlworkbench:GenerateSession",
                        "sqlworkbench:GetAccountInfo",
                        "sqlworkbench:GetAccountSettings",
                        "sqlworkbench:GetUserInfo",
                        "sqlworkbench:GetUserWorkspaceSettings",
                        "sqlworkbench:PutUserWorkspaceSettings",
                        "sqlworkbench:ListRedshiftClusters",
                        "sqlworkbench:ListConnections",
                        "sqlworkbench:ListTaggedResources",
                        "sqlworkbench:ListTabs",
                        "sqlworkbench:PutTab",
                        "sqlworkbench:DeleteTab",
                        "sqlworkbench:DriverExecute",
                        "sqlworkbench:ListQueryExecutionHistory",
                        "sqlworkbench:GetQueryExecutionHistory",
                        "sqlworkbench:GetAutocompletionMetadata",
                        "sqlworkbench:GetAutocompletionResource"
                    ],
                    resources=["*"]
                ),
                # Query Editor v2 finds the user's own resources by tag
                iam.PolicyStatement(
                    actions=["tag:GetResources"],
                    resources=["*"],
                    conditions={"StringEquals": {"aws:CalledViaLast": "sqlworkbench.amazonaws.com"}}
                ),
                # Connections to the warehouse: each user creates and uses only their own
                iam.PolicyStatement(
                    actions=["sqlworkbench:CreateConnection"],
                    resources=["*"],
                    conditions={"StringEquals": {"aws:RequestTag/sqlworkbench-resource-owner": owned_by_caller}}
                ),
                iam.PolicyStatement(
                    actions=[
                        "sqlworkbench:GetConnection",
                        "sqlworkbench:UpdateConnection",
                        "sqlworkbench:DeleteConnection",
                        "sqlworkbench:AssociateConnectionWithTab",
                        "sqlworkbench:AssociateQueryWithTab",
                        "sqlworkbench:ListTagsForResource"
                    ],
                    resources=["*"],
                    conditions={"StringEquals": {"aws:ResourceTag/sqlworkbench-resource-owner": owned_by_caller}}
                ),
                iam.PolicyStatement(
                    actions=["sqlworkbench:TagResource"],
                    resources=["*"],
                    conditions={
                        "ForAllValues:StringEquals": {"aws:TagKeys": "sqlworkbench-resource-owner"},
                        "StringEquals": {
                            "aws:ResourceTag/sqlworkbench-resource-owner": owned_by_caller,
                            "aws:RequestTag/sqlworkbench-resource-owner": owned_by_caller
                        }
                    }
                )
            ]).to_json()
        )

        # --- Per region: group, access and Lake Formation grants -----------------------

        for region in BI_REGIONS:
            label = region.upper()

            # Who: membership is managed in Identity Center, not here
            group = identitystore.CfnGroup(
                self, f"{label}AnalystsGroup",
                identity_store_id=config.identity_store_id,
                display_name=config.resource_name(f"bi-{region}"),
                description=f"BI analysts, {label}"
            )

            # Console access (Query Editor v2) in this account
            sso.CfnAssignment(
                self, f"{label}AnalystsAssignment",
                instance_arn=config.sso_instance_arn,
                permission_set_arn=permission_set.attr_permission_set_arn,
                principal_type="GROUP",
                principal_id=group.attr_group_id,
                target_type="AWS_ACCOUNT",
                target_id=self.account
            )

            # Sign-in to Redshift as an Identity Center user
            sso.CfnApplicationAssignment(
                self, f"{label}AnalystsRedshiftAssignment",
                application_arn=redshift_idc_application.attr_idc_managed_application_arn,
                principal_type="GROUP",
                principal_id=group.attr_group_id
            )

            # What data: Lake Formation sees the group through trusted identity propagation
            group_principal = lakeformation.CfnPrincipalPermissions.DataLakePrincipalProperty(
                data_lake_principal_identifier=f"arn:{self.partition}:identitystore:::group/{group.attr_group_id}"
            )

            lakeformation.CfnPrincipalPermissions(
                self, f"{label}GoldDatabaseGrant",
                principal=group_principal,
                resource=lakeformation.CfnPrincipalPermissions.ResourceProperty(
                    database=lakeformation.CfnPrincipalPermissions.DatabaseResourceProperty(
                        catalog_id=self.account,
                        name=gold_database.database_name
                    )
                ),
                permissions=["DESCRIBE"],
                permissions_with_grant_option=[]
            )

            # Read every gold table, current and future. Gold is empty, so there is no
            # regional PII rule yet: once tables exist, replace this with SELECT on one
            # data cell filter per table (AWS::LakeFormation::DataCellsFilter) whose row
            # filter keeps this region's rows (see README).
            lakeformation.CfnPrincipalPermissions(
                self, f"{label}GoldTablesGrant",
                principal=group_principal,
                resource=lakeformation.CfnPrincipalPermissions.ResourceProperty(
                    table=lakeformation.CfnPrincipalPermissions.TableResourceProperty(
                        catalog_id=self.account,
                        database_name=gold_database.database_name,
                        table_wildcard={}
                    )
                ),
                permissions=["SELECT"],
                permissions_with_grant_option=[]
            )

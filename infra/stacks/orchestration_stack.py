from aws_cdk import (
    ArnFormat,
    Stack,
    aws_ec2 as ec2,
    aws_glue as glue,
    aws_iam as iam,
    aws_mwaa as mwaa,
    aws_s3 as s3,
    aws_s3_assets as s3_assets,
    aws_s3_deployment as s3_deployment
)
from constructs import Construct

from config import EnvConfig

class OrchestrationStack(Stack):

    def __init__(
        self, scope: Construct, construct_id: str,
        config: EnvConfig,
        vpc: ec2.IVpc,
        jobs: list[glue.IJob],
        **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Managed Airflow (MWAA) schedules the Glue jobs in ProcessingStack. DAGs are plain
        # Airflow, so they would run on any Airflow, which avoids vendor lock-in.
        name = config.resource_name("airflow")

        # MWAA requires versioning and all public access blocked on its source bucket
        dags_s3 = s3.Bucket(
            self, "DagsS3",
            bucket_name_prefix=config.resource_name("dags"),
            bucket_namespace=s3.BucketNamespace.ACCOUNT_REGIONAL,
            versioned=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL
        )

        # DAGs: same mechanism as the Glue scripts in DataStack. CDK zips infra/dags/ into its
        # bootstrap assets bucket at synth, and at deploy time a CDK helper Lambda copies the
        # zip, unzips it and syncs the files under dags/, deleting DAGs no longer in
        # infra/dags/ (prune, limited to the dags/ prefix).
        dags = s3_assets.Asset(self, "DagsAsset", path="dags")

        # Passed with without_policy_updates() so CDK cannot add its broader default grants.
        # No log permissions: the helper reports failures back to CloudFormation directly.
        dags_deployment_role = iam.Role(
            self, "DagsDeploymentRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"), # pyright: ignore[reportArgumentType]
            inline_policies={"DeployDags": iam.PolicyDocument(statements=[
                # Download this deployment's zip only
                iam.PolicyStatement(
                    actions=["s3:GetObject"],
                    resources=[dags.bucket.arn_for_objects(dags.s3_object_key)]
                ),
                # Sync: list what is there, upload new or changed DAGs, delete removed ones
                iam.PolicyStatement(actions=["s3:ListBucket"], resources=[dags_s3.bucket_arn]),
                iam.PolicyStatement(
                    actions=["s3:PutObject", "s3:DeleteObject"],
                    resources=[dags_s3.arn_for_objects("dags/*")]
                )
            ])}
        )

        s3_deployment.BucketDeployment(
            self, "DagsDeployment",
            sources=[s3_deployment.Source.bucket(dags.bucket, dags.s3_object_key)],
            destination_bucket=dags_s3,
            destination_key_prefix="dags/",
            role=dags_deployment_role.without_policy_updates()
        )

        # MWAA requires a self-referencing all-traffic ingress rule so Airflow's components
        # (scheduler, workers, web server, metadata database) can talk to each other
        airflow_sg = ec2.SecurityGroup(self, "AirflowSG", vpc=vpc)
        airflow_sg.add_ingress_rule(airflow_sg, ec2.Port.all_traffic())

        # Every permission the environment has is listed here: AWS's minimum for an MWAA
        # execution role (AWS-owned key), scoped to this environment and bucket, plus
        # running the Glue jobs. Airflow only starts jobs and never touches the lake's
        # data, so it has no Lake Formation grants.
        execution_role = iam.Role(
            self, "AirflowExecutionRole",
            assumed_by=iam.CompositePrincipal(
                iam.ServicePrincipal("airflow.amazonaws.com"), # pyright: ignore[reportArgumentType]
                iam.ServicePrincipal("airflow-env.amazonaws.com") # pyright: ignore[reportArgumentType]
            ),
            inline_policies={"Airflow": iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    actions=["airflow:PublishMetrics"],
                    resources=[self.format_arn(service="airflow", resource="environment", resource_name=name)]
                ),
                # Read DAGs; MWAA also checks the bucket is not public
                iam.PolicyStatement(
                    actions=["s3:GetObject*", "s3:GetBucket*", "s3:List*"],
                    resources=[dags_s3.bucket_arn, dags_s3.arn_for_objects("*")]
                ),
                iam.PolicyStatement(actions=["s3:GetAccountPublicAccessBlock"], resources=["*"]),
                # Airflow's own log groups; the reads let the Airflow UI show task logs
                iam.PolicyStatement(
                    actions=[
                        "logs:CreateLogStream",
                        "logs:CreateLogGroup",
                        "logs:PutLogEvents",
                        "logs:GetLogEvents",
                        "logs:GetLogRecord",
                        "logs:GetLogGroupFields",
                        "logs:GetQueryResults",
                        "logs:DescribeLogStreams"
                    ],
                    resources=[self.format_arn(
                        service="logs", resource="log-group", resource_name=f"airflow-{name}-*",
                        arn_format=ArnFormat.COLON_RESOURCE_NAME
                    )]
                ),
                iam.PolicyStatement(actions=["logs:DescribeLogGroups"], resources=["*"]),
                # No resource-level permissions
                iam.PolicyStatement(actions=["cloudwatch:PutMetricData"], resources=["*"]),
                # The Celery task queue lives in an MWAA-owned account, hence any account
                iam.PolicyStatement(
                    actions=[
                        "sqs:ChangeMessageVisibility",
                        "sqs:DeleteMessage",
                        "sqs:GetQueueAttributes",
                        "sqs:GetQueueUrl",
                        "sqs:ReceiveMessage",
                        "sqs:SendMessage"
                    ],
                    resources=[f"arn:{self.partition}:sqs:{self.region}:*:airflow-celery-*"]
                ),
                # The queue is encrypted with an AWS-owned key: any key outside this
                # account, and only when used through SQS
                iam.PolicyStatement(
                    actions=["kms:Decrypt", "kms:DescribeKey", "kms:GenerateDataKey*", "kms:Encrypt"],
                    not_resources=[f"arn:{self.partition}:kms:*:{self.account}:key/*"],
                    conditions={"StringLike": {"kms:ViaService": [f"sqs.{self.region}.amazonaws.com"]}}
                ),
                # Start the Glue jobs and follow their runs
                iam.PolicyStatement(
                    actions=["glue:GetJob", "glue:StartJobRun", "glue:GetJobRun", "glue:GetJobRuns"],
                    resources=[job.job_arn for job in jobs]
                )
            ])}
        )

        # Private: in two isolated subnets (MWAA takes exactly two, in different AZs), with
        # the web server reachable only from inside the VPC. MWAA creates the endpoints for
        # its metadata database and web server (endpoint management SERVICE, the default);
        # NetworkStack has the endpoints for the AWS services Airflow calls.
        mwaa.CfnEnvironment(
            self, "AirflowEnvironment",
            name=name,
            airflow_version="3.0.6",
            environment_class="mw1.micro",
            execution_role_arn=execution_role.role_arn,
            source_bucket_arn=dags_s3.bucket_arn,
            dag_s3_path="dags",
            network_configuration=mwaa.CfnEnvironment.NetworkConfigurationProperty(
                subnet_ids=vpc.select_subnets(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED).subnet_ids[:2],
                security_group_ids=[airflow_sg.security_group_id]
            ),
            webserver_access_mode="PRIVATE_ONLY",
            # Task logs, so failed Glue triggers can be traced
            logging_configuration=mwaa.CfnEnvironment.LoggingConfigurationProperty(
                task_logs=mwaa.CfnEnvironment.ModuleLoggingConfigurationProperty(enabled=True, log_level="INFO")
            )
        )

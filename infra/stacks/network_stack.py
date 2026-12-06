from aws_cdk import (
    Stack,
    aws_ec2 as ec2
)
from constructs import Construct

class NetworkStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.vpc = ec2.Vpc(self, "MediaCompanyVPC",
            ip_addresses=ec2.IpAddresses.cidr("10.0.0.0/16"),
            max_azs=3, 
            nat_gateways=1, # One NAT gateway to save money, trading off fault tolerance
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                ec2.SubnetConfiguration(name="private_egress", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS, cidr_mask=24),
                ec2.SubnetConfiguration(name="private_isolated", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24)
            ]
        )

        self.vpc.add_gateway_endpoint("S3Endpoint",
            service=ec2.GatewayVpcEndpointAwsService.S3
        )

        # Glue jobs in isolated subnets have no NAT, so they reach the Glue API
        # (Data Catalog) through this endpoint. Only one private-DNS endpoint per
        # service is allowed in a VPC, so it lives here as shared infrastructure.
        self.vpc.add_interface_endpoint("GlueEndpoint",
            service=ec2.InterfaceVpcEndpointAwsService.GLUE,
            subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            private_dns_enabled=True
        )

        # Glue jobs in isolated subnets get the S3 credentials for Lake Formation-governed
        # tables from the Lake Formation API, which they reach through this endpoint
        self.vpc.add_interface_endpoint("LakeFormationEndpoint",
            service=ec2.InterfaceVpcEndpointAwsService.LAKE_FORMATION,
            subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            private_dns_enabled=True
        )

        # MWAA runs Airflow's containers in an AWS-owned account but attaches them to the
        # isolated subnets, so every AWS call they make leaves from there and, with no NAT,
        # needs an endpoint. MWAA creates endpoints only for its own metadata database and
        # web server. These cover the rest: the MWAA control plane (Airflow), the Celery
        # task queue (SQS), logs and metrics (CloudWatch) and SQS encryption (KMS). The DAGs
        # bucket is reached through the S3 gateway endpoint and Glue through the endpoint above.
        for construct_id, service in [
            ("AirflowApiEndpoint", ec2.InterfaceVpcEndpointAwsService.AIRFLOW_API),
            ("AirflowEnvEndpoint", ec2.InterfaceVpcEndpointAwsService.AIRFLOW_ENV),
            ("AirflowOpsEndpoint", ec2.InterfaceVpcEndpointAwsService.AIRFLOW_OPS),
            ("SqsEndpoint", ec2.InterfaceVpcEndpointAwsService.SQS),
            ("LogsEndpoint", ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS),
            ("MonitoringEndpoint", ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_MONITORING),
            ("KmsEndpoint", ec2.InterfaceVpcEndpointAwsService.KMS)
        ]:
            self.vpc.add_interface_endpoint(construct_id,
                service=service,
                subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
                private_dns_enabled=True
            )

        self.vpc.add_flow_log("FlowLog")
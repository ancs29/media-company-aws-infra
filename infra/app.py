import aws_cdk as cdk

from stacks.data_stack import DataStack
from stacks.network_stack import NetworkStack
from stacks.streaming_stack import StreamingStack
from stacks.processing_stack import ProcessingStack
from stacks.consumer_stack import ConsumerStack
from stacks.orchestration_stack import OrchestrationStack
from stacks.bi_stack import BIStack

from config import ENVS

app = cdk.App()
config = ENVS[app.node.try_get_context("env") or "dev"]
env = cdk.Environment(account=config.account, region=config.region)

data_stack = DataStack(
    app, "DataStack",
    config=config,
    env=env
)

network_stack = NetworkStack(
    app, "NetworkStack",
    env=env
)

streaming_stack = StreamingStack(
    app, "StreamingStack",
    config=config,
    vpc=network_stack.vpc,
    env=env
)

processing_stack = ProcessingStack(
    app, "ProcessingStack",
    config=config,
    vpc=network_stack.vpc,
    scripts=data_stack.scripts_s3,
    landing=data_stack.landing_s3,
    bronze_database=data_stack.bronze_database,
    silver_database=data_stack.silver_database,
    gold_database=data_stack.gold_database,
    env=env
)

consumer_stack = ConsumerStack(
    app, "ConsumerStack",
    config=config,
    vpc=network_stack.vpc,
    env=env
)

orchestration_stack = OrchestrationStack(
    app, "OrchestrationStack",
    config=config,
    vpc=network_stack.vpc,
    jobs=processing_stack.jobs,
    env=env
)

bi_stack = BIStack(
    app, "BIStack",
    config=config,
    gold_database=data_stack.gold_database,
    workgroup=consumer_stack.workgroup,
    redshift_idc_application=consumer_stack.idc_application,
    env=env
)

app.synth()

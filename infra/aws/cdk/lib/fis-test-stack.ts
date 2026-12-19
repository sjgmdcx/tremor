// Test resources for the Tremor AWS FIS integration (feature 9).
// Equivalent to infra/aws/cloudformation/fis-test.yaml. Non-production accounts only.
import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as fis from "aws-cdk-lib/aws-fis";
import * as iam from "aws-cdk-lib/aws-iam";
import * as sqs from "aws-cdk-lib/aws-sqs";
import { Construct } from "constructs";

export interface FisTestStackProps extends cdk.StackProps {
  runnerPrincipalArn: string;
  targetTagValue: string;
}

export class FisTestStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: FisTestStackProps) {
    super(scope, id, props);

    const tagKey = "tremor-chaos";

    const instance = new ec2.CfnInstance(this, "TestInstance", {
      imageId: ec2.MachineImage.latestAmazonLinux2023().getImage(this).imageId,
      instanceType: "t3.micro",
      tags: [
        { key: tagKey, value: props.targetTagValue },
        { key: "Name", value: "tremor-fis-test" },
      ],
    });

    const fisRole = new iam.Role(this, "FisServiceRole", {
      assumedBy: new iam.ServicePrincipal("fis.amazonaws.com"),
      inlinePolicies: {
        "stop-start-tagged-instances": new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({
              actions: ["ec2:StopInstances", "ec2:StartInstances", "ec2:DescribeInstances"],
              resources: [`arn:${this.partition}:ec2:${this.region}:${this.account}:instance/*`],
              conditions: { StringEquals: { [`aws:ResourceTag/${tagKey}`]: props.targetTagValue } },
            }),
          ],
        }),
      },
    });

    new fis.CfnExperimentTemplate(this, "ExperimentTemplate", {
      description: "Stop the tagged Tremor test instance for five minutes",
      roleArn: fisRole.roleArn,
      stopConditions: [{ source: "none" }],
      targets: {
        TestInstances: {
          resourceType: "aws:ec2:instance",
          selectionMode: "ALL",
          resourceTags: { [tagKey]: props.targetTagValue },
        },
      },
      actions: {
        StopInstances: {
          actionId: "aws:ec2:stop-instances",
          parameters: { startInstancesAfterDuration: "PT5M" },
          targets: { Instances: "TestInstances" },
        },
      },
      tags: { [tagKey]: "test" },
    });

    const runnerRole = new iam.Role(this, "TremorRunnerRole", {
      assumedBy: new iam.ArnPrincipal(props.runnerPrincipalArn),
      inlinePolicies: {
        "fis-observe-and-stop": new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({
              actions: ["fis:GetExperiment", "fis:StopExperiment"],
              resources: [`arn:${this.partition}:fis:${this.region}:${this.account}:experiment/*`],
            }),
          ],
        }),
      },
    });

    const queue = new sqs.Queue(this, "StateChangeQueue", {
      retentionPeriod: cdk.Duration.days(14),
    });

    const rule = new events.Rule(this, "FisStateChangeRule", {
      description: "FIS experiment state changes, delivered to the test queue",
      eventPattern: {
        source: ["aws.fis"],
        detailType: ["FIS Experiment State Change"],
      },
    });
    rule.addTarget(new targets.SqsQueue(queue));

    new cdk.CfnOutput(this, "ExperimentTemplateNote", {
      value: "Look up the experiment template id in the FIS console or with aws fis list-experiment-templates",
    });
    new cdk.CfnOutput(this, "TremorRunnerRoleArn", { value: runnerRole.roleArn });
    new cdk.CfnOutput(this, "StateChangeQueueUrl", { value: queue.queueUrl });
    new cdk.CfnOutput(this, "TestInstanceId", { value: instance.ref });
  }
}

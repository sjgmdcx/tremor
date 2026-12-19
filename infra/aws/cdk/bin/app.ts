#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { FisTestStack } from "../lib/fis-test-stack";

const app = new cdk.App();
const runnerPrincipalArn = app.node.tryGetContext("runnerPrincipalArn") as string | undefined;
const targetTagValue = (app.node.tryGetContext("targetTagValue") as string | undefined) ?? "test";

if (!runnerPrincipalArn || runnerPrincipalArn.includes("replace-me")) {
  throw new Error("Set runnerPrincipalArn in cdk.json or with -c runnerPrincipalArn=<arn>");
}

new FisTestStack(app, "TremorFisTest", { runnerPrincipalArn, targetTagValue });

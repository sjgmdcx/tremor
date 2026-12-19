# Test resources for the Tremor AWS FIS integration (feature 9).
# Equivalent to infra/aws/cloudformation/fis-test.yaml. Non-production accounts only.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {}

variable "runner_principal_arn" {
  type        = string
  description = "IAM principal (role or user ARN) that runs `tremor fis`."
}

variable "target_tag_value" {
  type    = string
  default = "test"
}

variable "ami_id" {
  type        = string
  description = "AMI for the test instance. Amazon Linux 2023 works."
}

data "aws_partition" "current" {}
data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

resource "aws_instance" "test" {
  ami           = var.ami_id
  instance_type = "t3.micro"
  tags = {
    "tremor-chaos" = var.target_tag_value
    Name           = "tremor-fis-test"
  }
}

data "aws_iam_policy_document" "fis_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["fis.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "fis" {
  name               = "tremor-fis-service"
  assume_role_policy = data.aws_iam_policy_document.fis_trust.json
}

data "aws_iam_policy_document" "fis_actions" {
  statement {
    actions   = ["ec2:StopInstances", "ec2:StartInstances", "ec2:DescribeInstances"]
    resources = ["arn:${data.aws_partition.current.partition}:ec2:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/tremor-chaos"
      values   = [var.target_tag_value]
    }
  }
}

resource "aws_iam_role_policy" "fis_actions" {
  name   = "stop-start-tagged-instances"
  role   = aws_iam_role.fis.id
  policy = data.aws_iam_policy_document.fis_actions.json
}

resource "aws_fis_experiment_template" "stop_test_instance" {
  description = "Stop the tagged Tremor test instance for five minutes"
  role_arn    = aws_iam_role.fis.arn

  stop_condition {
    source = "none"
  }

  target {
    name           = "TestInstances"
    resource_type  = "aws:ec2:instance"
    selection_mode = "ALL"
    resource_tag {
      key   = "tremor-chaos"
      value = var.target_tag_value
    }
  }

  action {
    name      = "StopInstances"
    action_id = "aws:ec2:stop-instances"
    target {
      key   = "Instances"
      value = "TestInstances"
    }
    parameter {
      key   = "startInstancesAfterDuration"
      value = "PT5M"
    }
  }

  tags = {
    "tremor-chaos" = "test"
  }
}

data "aws_iam_policy_document" "runner_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [var.runner_principal_arn]
    }
  }
}

resource "aws_iam_role" "runner" {
  name               = "tremor-runner"
  assume_role_policy = data.aws_iam_policy_document.runner_trust.json
}

data "aws_iam_policy_document" "runner_actions" {
  statement {
    actions   = ["fis:GetExperiment", "fis:StopExperiment"]
    resources = ["arn:${data.aws_partition.current.partition}:fis:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:experiment/*"]
  }
}

resource "aws_iam_role_policy" "runner_actions" {
  name   = "fis-observe-and-stop"
  role   = aws_iam_role.runner.id
  policy = data.aws_iam_policy_document.runner_actions.json
}

resource "aws_sqs_queue" "state_changes" {
  name                      = "tremor-fis-state-changes"
  message_retention_seconds = 1209600
}

data "aws_iam_policy_document" "queue_from_rule" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.state_changes.arn]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.fis_state_change.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "state_changes" {
  queue_url = aws_sqs_queue.state_changes.id
  policy    = data.aws_iam_policy_document.queue_from_rule.json
}

resource "aws_cloudwatch_event_rule" "fis_state_change" {
  name        = "tremor-fis-state-change"
  description = "FIS experiment state changes, delivered to the test queue"
  event_pattern = jsonencode({
    source        = ["aws.fis"]
    "detail-type" = ["FIS Experiment State Change"]
  })
}

resource "aws_cloudwatch_event_target" "queue" {
  rule = aws_cloudwatch_event_rule.fis_state_change.name
  arn  = aws_sqs_queue.state_changes.arn
  id   = "fis-state-changes-queue"
}

output "experiment_template_id" {
  value = aws_fis_experiment_template.stop_test_instance.id
}

output "tremor_runner_role_arn" {
  value = aws_iam_role.runner.arn
}

output "state_change_queue_url" {
  value = aws_sqs_queue.state_changes.url
}

output "test_instance_id" {
  value = aws_instance.test.id
}

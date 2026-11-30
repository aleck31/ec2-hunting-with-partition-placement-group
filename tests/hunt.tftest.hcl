# Offline checks (mock AWS provider) that re-applying never replaces hunted instances
mock_provider "aws" {
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::123456789012:policy/s3" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/ec2" }
  }
  mock_resource "aws_iam_instance_profile" {
    defaults = { arn = "arn:aws:iam::123456789012:instance-profile/ec2" }
  }
  mock_data "aws_ec2_instance_type" {
    defaults = { default_cores = 4 }
  }
}

variables {
  aws_vpc_id               = "vpc-0123456789abcdef0"
  aws_availability_zone_id = "apne1-az4"
  s3_bucket                = "bucket"
}

run "hunt" {
  assert {
    condition     = aws_instance.client_ppg["0"].cpu_options[0].core_count == 4 && aws_instance.client_ppg["0"].cpu_options[0].threads_per_core == 1
    error_message = "cpu_options must set core_count with threads_per_core, or SMT stays on"
  }
  assert {
    condition     = [for k in sort(keys(output.instances)) : output.instances[k].partition] == [1, 2, 3, 4, 5, 6, 7]
    error_message = "Expected one instance in each of the 7 partitions"
  }
}

run "input_changes_keep_instances" {
  command = plan
  variables {
    ami_id        = "ami-0123456789abcdef0"
    instance_type = "c7i.2xlarge"
  }
  # The mock provider doesn't model ForceNew or stop/start, so check that planned values stay at the deployed ones
  assert {
    condition     = aws_instance.client_ppg["0"].ami != "ami-0123456789abcdef0"
    error_message = "Changing the AMI would replace hunted instances"
  }
  assert {
    condition     = aws_instance.client_ppg["0"].instance_type == "c8i.2xlarge"
    error_message = "Changing the instance type would stop/start hunted instances"
  }
  assert {
    condition     = strcontains(data.cloudinit_config.cloudinit_client.rendered, "TUNE_HOST=false")
    error_message = "With ami_id the boot script must leave host tuning to the AMI"
  }
}

run "partitions_wrap_and_unplaced_follow" {
  command = plan
  variables {
    instance_count          = 9
    unplaced_instance_count = 2
  }
  assert {
    condition     = aws_instance.client_ppg["7"].placement_partition_number == 1 && aws_instance.client_ppg["8"].placement_partition_number == 2
    error_message = "Instances beyond 7 must wrap around the partitions"
  }
  assert {
    condition     = output.instances["8"].in_placement_group && !output.instances["9"].in_placement_group && !output.instances["10"].in_placement_group
    error_message = "Unplaced instances must take the indices after instance_count, outside the group"
  }
}

run "keep_winner_and_new_batch" {
  variables {
    keep_instances = [3]
    index_offset   = 7
  }
  assert {
    condition     = toset(keys(output.instances)) == toset(["3", "7", "8", "9", "10", "11", "12", "13"]) && output.instances["3"].id == run.hunt.instances["3"].id
    error_message = "A new batch must take fresh indices and leave the kept instance unchanged"
  }
  assert {
    condition     = output.instances["7"].partition == 1 && output.instances["13"].partition == 7
    error_message = "A new batch must continue round-robin over the partitions"
  }
}

run "keep_from_two_batches" {
  command = plan
  variables {
    keep_instances = [3, 12]
    index_offset   = 14
  }
  assert {
    condition     = output.instances["12"].in_placement_group && output.instances["12"].id == run.keep_winner_and_new_batch.instances["12"].id
    error_message = "An instance kept from a later batch must stay unchanged and in the placement group"
  }
}

run "new_batch_overlapping_a_kept_index_is_refused" {
  command = plan
  variables {
    keep_instances = [3, 8]
    index_offset   = 7
  }
  expect_failures = [aws_instance.client_ppg]
}

run "keep_winner" {
  variables {
    keep_instances = [3]
  }
  assert {
    condition     = keys(output.instances) == ["3"] && output.instances["3"].id == run.hunt.instances["3"].id
    error_message = "keep_instances must keep only the winner, unchanged"
  }
}

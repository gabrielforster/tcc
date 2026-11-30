data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"] # Canonical

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

resource "aws_instance" "app" {
  ami                         = data.aws_ami.ubuntu.id
  instance_type               = var.instance_type
  subnet_id                   = aws_subnet.public.id
  vpc_security_group_ids      = [aws_security_group.app.id]
  iam_instance_profile        = aws_iam_instance_profile.instance.name
  availability_zone           = var.availability_zone
  monitoring                  = false
  ebs_optimized               = true
  associate_public_ip_address = true # outbound access during first boot, before the EIP lands

  # Unlimited: a throttled CPU during a demo is worse than a few cents of credits.
  credit_specification {
    cpu_credits = "unlimited"
  }

  # Hop limit 2: containers on the Docker bridge are one hop further than the host.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
    instance_metadata_tags      = "disabled"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_size_gb
    encrypted             = true
    delete_on_termination = true
  }

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    data_volume_id = aws_ebs_volume.data.id
  })
  # Safe to replace: all state is on the data volume.
  user_data_replace_on_change = true

  tags = {
    Name = "tcc-prod"
  }

  lifecycle {
    # most_recent would otherwise replace the instance on every Ubuntu release.
    ignore_changes = [ami]
  }
}

# Separate volume so the instance is disposable. The AWS-managed key: a CMK would not
# change who can read a volume only this instance attaches.
#trivy:ignore:AVD-AWS-0027
resource "aws_ebs_volume" "data" {
  availability_zone = var.availability_zone
  size              = var.data_volume_size_gb
  type              = "gp3"
  encrypted         = true

  tags = {
    Name = "tcc-prod-data"
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_volume_attachment" "data" {
  device_name = "/dev/sdf" # surfaces as NVMe on Nitro; user data finds it by volume id
  volume_id   = aws_ebs_volume.data.id
  instance_id = aws_instance.app.id

  stop_instance_before_detaching = true
}

resource "aws_eip" "app" {
  domain = "vpc"

  tags = {
    Name = "tcc-prod"
  }
}

resource "aws_eip_association" "app" {
  allocation_id = aws_eip.app.id
  instance_id   = aws_instance.app.id
}

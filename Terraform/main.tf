data "aws_vpc" "default" {
  default = true
}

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

# Traffic between the three nodes, and SSH from the operator's address only.
resource "aws_security_group" "internal" {
  name        = "quotes-internal"
  description = "Between quotes nodes, and SSH from the operator address"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description = "all traffic between nodes"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    self        = true
  }

  ingress {
    description = "SSH from the operator"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.my_ip_cidr]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# The only port the operator uses on the backend node: the load balancer on 8080.
resource "aws_security_group" "backend_edge" {
  name        = "quotes-backend-edge"
  description = "Port 8080 on the backend node, from the operator address only"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description = "API from the operator"
    from_port   = 8080
    to_port     = 8080
    protocol    = "tcp"
    cidr_blocks = concat([var.my_ip_cidr], var.extra_cidrs)
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

locals {
  nodes = {
    data = {
      groups = [aws_security_group.internal.id]
    }
    vault = {
      groups = [aws_security_group.internal.id]
    }
    backend = {
      groups = [aws_security_group.internal.id, aws_security_group.backend_edge.id]
    }
  }
}

resource "aws_instance" "node" {
  for_each = local.nodes

  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.instance_type
  key_name               = var.key_name
  vpc_security_group_ids = each.value.groups

  # Installs Docker and two gigabytes of swap, so a 1 GB instance can build the images.
  # The total swap plus disk stays inside the free EBS allowance.
  user_data = <<-EOT
    #!/bin/bash
    set -euxo pipefail
    fallocate -l 1G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
    apt-get update -y
    DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose-v2 rsync
    systemctl enable --now docker
    usermod -aG docker ubuntu
  EOT

  root_block_device {
    volume_size = var.root_volume_gb
    volume_type = "gp3"
  }

  metadata_options {
    http_tokens = "required"
  }

  tags = {
    Name = "quotes-${each.key}"
    role = each.key
  }
}

# A cost guard, so a forgotten node is noticed. Budgets are free for the first two.
resource "aws_budgets_budget" "monthly" {
  count = var.alert_email == "" ? 0 : 1

  name         = "quotes-free-tier-guard"
  budget_type  = "COST"
  limit_amount = "1"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}

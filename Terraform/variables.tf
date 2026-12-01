variable "region" {
  description = "AWS region. Choose one where the instance type below is marked Free tier eligible in the console."
  type        = string
  default     = "ap-south-1"
}

variable "instance_type" {
  description = "Instance type for all three nodes. Keep it on the free-tier list for your account."
  type        = string
  default     = "t3.micro"
}

variable "key_name" {
  description = "Name of an EC2 key pair that already exists in the region."
  type        = string
}

variable "my_ip_cidr" {
  description = "Your public address with /32, for example 203.0.113.7/32. SSH and port 8080 open only to it."
  type        = string

  validation {
    condition     = can(cidrhost(var.my_ip_cidr, 0)) && endswith(var.my_ip_cidr, "/32")
    error_message = "my_ip_cidr must be a single address, written with /32."
  }
}

variable "alert_email" {
  description = "Address that receives AWS budget alerts. Leave empty to create no budget alert."
  type        = string
  default     = ""
}

variable "root_volume_gb" {
  description = "Root disk per node. Three nodes at 8 GB stay inside the 30 GB free EBS allowance with swap."
  type        = number
  default     = 8
}

variable "extra_cidrs" {
  description = "Extra addresses allowed to open the website (port 8080) only, for example a mentor's address. SSH is never opened to these."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.extra_cidrs : can(cidrhost(c, 0))])
    error_message = "Each extra address must be an IP address or a CIDR range, for example 203.0.113.5/32."
  }
}

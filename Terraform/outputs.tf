output "nodes" {
  description = "Addresses of each node. deploy/deploy.sh reads this."
  value = {
    for role, node in aws_instance.node : role => {
      instance_id = node.id
      public_ip   = node.public_ip
      private_ip  = node.private_ip
    }
  }
}

output "website_url" {
  description = "The address of the website and API. deploy.sh writes it to mentor/website.json."
  value       = "http://${aws_instance.node["backend"].public_ip}:8080"
}

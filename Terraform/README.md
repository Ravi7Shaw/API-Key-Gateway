# Terraform: three free-tier nodes

This creates three small EC2 instances in your default VPC, deploys the quotes stack to them, and gives you one
URL to test. The three nodes are:

| Node | Runs | Private traffic |
|---|---|---|
| `data` | PostgreSQL 15 and Redis 7 | port 5432 and 6379, from the other nodes |
| `vault` | the development Vault stub | port 8200, from the other nodes |
| `backend` | three API containers behind nginx | port 8080, from your address only |

## Free-tier arithmetic

The free tier gives 750 instance-hours a month for the account, across all instances, on the eligible types.

- Three nodes for one hour is 3 hours. Inside the limit.
- Three nodes left running all month is about 2,200 hours. Outside the limit, so it costs money.
- One node running all month is about 744 hours. Inside the limit, and it uses almost all of it.

Keep the test short and destroy it afterwards. Don't leave nodes running for days.

## Before you start

You need Terraform 1.6 or later, the AWS CLI configured for your account (`aws configure`), rsync, curl and
Python 3 on your computer. You also need an EC2 key pair that already exists in the region, and the private key
file for it.

Check the instance type in the EC2 console. Choose the region where `t3.micro` (or your chosen type) is marked
"Free tier eligible" for your account.

## Run it

The shortest way is the root script, from the repository root:

```sh
cp Terraform/terraform.tfvars.example Terraform/terraform.tfvars   # then edit it
SSH_KEY=~/.ssh/your-key.pem ./deploy.sh
```

To remove everything: `./destroy.sh`.

## Run the steps by hand

```sh
cd Terraform
cp terraform.tfvars.example terraform.tfvars      # then edit: key name, your address, alert email
terraform init
terraform plan                                    # read it: 3 instances, 2 security groups, 1 budget
terraform apply

cd ..
SSH_KEY=~/.ssh/your-key.pem ./deploy.sh    # creates the nodes, deploys, and prints the website address
```

`deploy.sh` finishes with `ready: http://<backend address>:8080` when the API answers. Then run the customer
check against that address, from the client folder:

```sh
cd client
python3 setup.py --api-key <key> --base-url http://<backend address>:8080
```

The operator credential for this test is `qop_dev-operator-not-for-production`, and the key is created with
the same steps as before, using that address.

## Tear down

Do this as soon as the test is done.

```sh
cd Terraform
terraform destroy
```

Then check the Billing console. The usage should show only free-tier hours for the test.

## What this is not

- **Not production.** The Vault node runs the development stub, the database password is `quotes`, and the
  operator credential is public. Anything beyond a test needs real Vault, real secrets and a load balancer
  with TLS.
- **Not load balanced across nodes.** The three API containers share one backend node behind nginx. Adding
  more backend nodes would need an Application Load Balancer, which is not free.
- **Not tested here.** I could not run Terraform or AWS from the environment this was written in. The HCL parses,
  and the compose files parse, but the first real `terraform apply` is the first real test.

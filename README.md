# tf-diagram-generator

Generate AWS architecture diagrams from Terraform state files.

Parses a Terraform v4 state file, infers resource relationships, and renders a visual diagram using the [diagrams](https://diagrams.mingrammer.com/) library (Graphviz).

![Example output](test_arch.png)

## Features

- **Three-tier VPC layout** — resources are automatically organized into Public Subnet, Private Subnet (Application), and Private Subnet (Data) clusters
- **Automatic edge inference** — traffic flow connections are derived from listener rules, target groups, security group ingress rules, DNS aliases, and CloudFront origins
- **Shared infrastructure support** — Terraform `data` sources (shared VPCs, ALBs, subnets) are rendered with a "(shared)" label
- **Selective visibility** — IAM, monitoring, security, and CI/CD resources are hidden by default and can be toggled with `--show-*` flags
- **Route53 deduplication** — duplicate DNS records across hosted zones are collapsed to a single node

### Supported resource types

| Category | Resources |
|---|---|
| Network | VPC, ALB/NLB, Internet Gateway, NAT Gateway, Route53, CloudFront, API Gateway |
| Compute | ECS (Cluster + Service), Lambda, EC2 |
| Database | RDS, Aurora, ElastiCache, OpenSearch |
| Storage | S3 |
| Security | IAM Roles, ACM, Secrets Manager, KMS, WAF |
| DevTools | CodeDeploy, SQS |
| Monitoring | CloudWatch Alarms, SNS |

## Prerequisites

- Python 3.12+
- [Graphviz](https://graphviz.org/download/) system binary
- [uv](https://docs.astral.sh/uv/) (recommended) or pip

```bash
# Install Graphviz
sudo apt-get install graphviz    # Debian/Ubuntu
brew install graphviz            # macOS
```

## Installation

```bash
# Clone and install dependencies
git clone <repo-url> && cd diagrams
uv sync
```

## Usage

```bash
uv run python generate_diagram.py <state_file> [options]
```

### Examples

```bash
# Basic usage — generates architecture.png
uv run python generate_diagram.py terraform.tfstate

# Custom output name, SVG format, left-to-right layout
uv run python generate_diagram.py terraform.tfstate -o my-infra -f svg -d LR

# Show all optional resource categories
uv run python generate_diagram.py terraform.tfstate --show-all -v

# Show only CI/CD and monitoring, exclude specific types
uv run python generate_diagram.py terraform.tfstate --show-cicd --show-monitoring --exclude aws_s3_bucket
```

### Options

| Flag | Description | Default |
|---|---|---|
| `-o`, `--output` | Output filename (without extension) | `architecture` |
| `-f`, `--format` | Output format: `png`, `svg`, `pdf`, `dot` | `png` |
| `-n`, `--name` | Diagram title | Derived from VPC name |
| `-d`, `--direction` | Layout direction: `TB`, `BT`, `LR`, `RL` | `TB` |
| `--exclude` | Resource types to exclude | — |
| `--show-iam` | Show IAM roles | off |
| `--show-monitoring` | Show CloudWatch alarms and SNS topics | off |
| `--show-security` | Show ACM, Secrets Manager, KMS, WAF | off |
| `--show-cicd` | Show CodeDeploy, SQS | off |
| `--show-all` | Show all optional categories | off |
| `--no-edge-labels` | Hide labels on edges | off |
| `-v`, `--verbose` | Enable debug logging | off |

## How it works

1. **Parse** — reads the Terraform state JSON and builds `Resource` objects with ID/ARN indexes for cross-referencing
2. **Resolve relationships** — infers containment (which resources nest inside which VPC/ECS cluster) and edges (traffic flow between resources) using security groups, listener rules, target groups, and DNS aliases
3. **Render** — creates a `diagrams` Diagram with Cluster boundaries for VPCs and subnet tiers, places nodes, and draws edges

### Edge inference

| Edge | How it's resolved |
|---|---|
| Route53 → CloudFront | DNS record alias matches CloudFront distribution alias |
| Route53 → ALB | DNS record alias target matches ALB DNS name |
| CloudFront → S3 | CloudFront origin domain matches S3 bucket domain |
| CloudFront → Lambda | Lambda function referenced in CloudFront dependencies |
| ALB → ECS | Listener rule → target group ARN → ECS service load_balancer config |
| ECS → Database | Security group ingress rules on ports 3306, 5432, 6379, 9200 |
| CodeDeploy → ECS | Deployment group dependencies reference ECS service |
| CloudWatch → ECS/SNS | Alarm dimensions/dependencies and alarm_actions ARNs |

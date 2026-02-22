# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A single-script Python tool that generates AWS architecture diagrams from Terraform state files (version 4). It uses the `diagrams` library (mingrammer) to produce visual diagrams showing VPCs, load balancers, ECS services, databases, and their relationships.

## Commands

```bash
# Install dependencies (uses uv)
uv sync

# Generate a diagram from a Terraform state file
uv run python generate_diagram.py <state_file> -o architecture -f png -v

# Common options
#   -o, --output         Output filename without extension (default: architecture)
#   -f, --format         png | svg | pdf | dot (default: png)
#   -n, --name           Diagram title (default: derived from VPC name)
#   -d, --direction      TB | BT | LR | RL (default: TB)
#   --exclude            Resource types to exclude
#   --show-iam           Show IAM roles (hidden by default)
#   --show-monitoring    Show CloudWatch alarms and SNS topics
#   --show-security      Show ACM certs, Secrets Manager, KMS, WAF
#   --show-cicd          Show CodeDeploy, SQS
#   --show-all           Show all optional resource categories
#   --no-edge-labels     Hide labels on edges
#   -v, --verbose        Debug logging
```

**System requirement:** Graphviz must be installed (`sudo apt-get install graphviz` or equivalent).

## Architecture

The entire tool lives in `generate_diagram.py` as a single self-contained script. `main.py` is a stub placeholder.

### Pipeline (in execution order)

1. **Config / CLI** (`Config` dataclass + `main()`) - Parses arguments into a `Config` object
2. **State parser** (`parse_state()`) - Reads Terraform state JSON, produces a list of `Resource` dataclasses plus ID and ARN indexes for cross-referencing
3. **Relationship resolver** (`resolve_relationships()`) - Infers two things from the parsed resources:
   - **Containment**: which resources nest inside which clusters (VPC, ECS cluster)
   - **Edges**: traffic flow connections (Route53->CloudFront, CloudFront->S3, ALB->ECS, ECS->databases via security group rules, CodeDeploy->ECS, CloudWatch->ECS)
4. **Diagram builder** (`build_diagram()`) - Creates `diagrams` Cluster/Node/Edge objects and renders the output image

### Key design decisions

- **Adaptive two-column layout**: The VPC occupies the left column with its 3 tiers (Public, Application, Data) stacked vertically via `rank=same` subgraphs and invisible ordering edges. Non-VPC sections are classified as **side** (right of VPC) or **full-width** (below everything) using an adaptive eligibility threshold. **Side eligibility**: a section qualifies as side only if (1) its node count ≤ `max(max_vpc_tier_width, 3)` — so it won't be wider than VPC tiers — and (2) it has at least one VPC edge. Up to N eligible sections (N = active VPC tier count) become side, smallest first; the rest become full-width. Side sections are paired with VPC tier ranks using shared `rank=same` subgraphs. Side sections are ordered by VPC proximity score (VPC→section = 0, section→VPC = 1, indirect = 2). **Full-width sections** use multi-row grid packing: sections are packed into rows of up to 4 columns (1 node=1col, 2-4 nodes=2cols, 5+=4cols), with new rows forced when a section has no connections to VPC or already-placed sections. Each fullwidth row gets its own `rank=same` subgraph, chained below VPC via invisible edges (VPC anchor → row_0 → row_1 → ...). Side sections render first in DOT source (ordering hint for right-of-VPC placement), then fullwidth sections render row by row. **No-VPC fallback**: when no VPC tiers are active, all sections become fullwidth and use grid packing — no side pairing is attempted. Sections are defined in `SECTION_DEFS` (CDN, Storage, Lambda Functions, DNS, API Gateway). Resources in `SECTION_RESOURCE_TYPES` are always pulled out of the VPC into their own section. Within the VPC, resources are classified into tiers via `Tier` enum and `VPC_TIER_MAP`: Public Subnet (ALB, IGW, NAT), Private Subnet - Application (ECS), and Private Subnet - Data (RDS, ElastiCache). Cross-section visible edges use `constraint=false` with `headlabel` positioning to avoid layout distortion.
- **Optional resource categories**: IAM, monitoring, security, and CI/CD resources are hidden by default. Use `--show-*` flags or `--show-all` to include them. Categories are defined in `OPTIONAL_RESOURCE_CATEGORIES` dict.
- **Data sources are included**: Shared infrastructure (VPC, ALB, subnets) appears as `data` sources in state files, not managed resources. The script renders them with a "(shared)" label suffix.
- **Resource classification**: Resources are split into four categories via sets at module level: `RESOURCE_MAP` (type->diagrams class mapping), `INFERENCE_ONLY` (used for edge inference but not rendered), `CLUSTER_TYPES` (become Cluster boundaries), `ALWAYS_HIDDEN` (sub-resources like bucket policies).
- **Edge inference chains**: ALB->ECS edges are resolved through a multi-hop chain: listener rule -> target group ARN -> ECS service's `load_balancer` config. Database edges are inferred from security group ingress rules on known ports (3306, 5432, 6379, 9200) with engine-aware labels (e.g. "Aurora MySQL" when the target resource's engine contains "aurora"). ECS->S3 edges are inferred from task definition container environment variables that match S3 bucket names.
- **Dynamic LB resolution**: `aws_lb` maps to ALB or NLB node class based on the `load_balancer_type` attribute (`resolve_lb_class()`).
- **Node classes are lazily imported** via `get_node_class()` with a module-level cache (`_class_cache`).
- **Route53 deduplication**: `deduplicate_route53()` collapses duplicate DNS records (same name across multiple hosted zones) to one node.

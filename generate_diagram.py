#!/usr/bin/env python3
"""Generate an AWS architecture diagram from a Terraform state file.

Uses the `diagrams` library (mingrammer) to produce a visual diagram showing
VPCs, load balancers, ECS services, databases, and their relationships.

Usage:
    python generate_diagram.py <state_file> [options]

Requires: diagrams>=0.23.4, Graphviz system binary
"""

import argparse
import importlib
import json
import logging
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

log = logging.getLogger(__name__)


class Tier(IntEnum):
    EXTERNAL = 0      # DNS, CDN, S3 (outside VPC)
    VPC_PUBLIC = 1     # IGW, NAT, ALB
    VPC_APP = 2        # ECS, Lambda (VPC-attached)
    VPC_DATA = 3       # RDS, ElastiCache, OpenSearch


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class Config:
    state_file_path: str
    output_filename: str = "architecture"
    output_format: str = "png"
    direction: str = "TB"
    diagram_name: str = ""
    exclude_types: list = field(default_factory=list)
    show_iam: bool = False
    show_monitoring: bool = False
    show_security: bool = False
    show_cicd: bool = False
    show_all: bool = False
    show_edge_labels: bool = True


# ---------------------------------------------------------------------------
# Parsed resource model
# ---------------------------------------------------------------------------

@dataclass
class Resource:
    address: str          # e.g. "module.ecs.aws_ecs_service.lb_service[\"api\"]"
    resource_type: str    # e.g. "aws_ecs_service"
    name: str             # TF logical name
    module: str           # e.g. "module.ecs"
    mode: str             # "managed" or "data"
    attributes: dict
    dependencies: list
    aws_id: str           # attributes.id
    arn: str              # attributes.arn (if present)
    label: str            # human-readable display label


# ---------------------------------------------------------------------------
# Resource type -> diagrams node class mapping
# ---------------------------------------------------------------------------

# (module_path, class_name) tuples for lazy import
RESOURCE_MAP: dict[str, tuple[str, str] | None] = {
    # Network
    "aws_vpc":                           None,  # rendered as Cluster
    "aws_subnets":                       None,  # data source, used for containment
    "aws_subnet":                        None,  # rendered as Cluster
    "aws_lb":                            None,  # dynamic: ALB or NLB
    "aws_alb":                           ("diagrams.aws.network", "ElbApplicationLoadBalancer"),
    "aws_internet_gateway":              ("diagrams.aws.network", "InternetGateway"),
    "aws_nat_gateway":                   ("diagrams.aws.network", "NATGateway"),
    "aws_route53_record":                ("diagrams.aws.network", "Route53"),
    "aws_route53_zone":                  None,  # data source, not rendered
    "aws_cloudfront_distribution":       ("diagrams.aws.network", "CloudFront"),
    "aws_cloudfront_origin_access_identity": None,  # not rendered
    "aws_cloudfront_response_headers_policy": None,  # not rendered
    "aws_api_gateway_rest_api":          ("diagrams.aws.network", "APIGateway"),

    # Compute
    "aws_ecs_cluster":                   ("diagrams.aws.compute", "ECS"),
    "aws_ecs_service":                   ("diagrams.aws.compute", "ECS"),
    "aws_ecs_task_definition":           None,  # metadata only
    "aws_lambda_function":               ("diagrams.aws.compute", "Lambda"),
    "aws_instance":                      ("diagrams.aws.compute", "EC2"),
    "aws_appautoscaling_target":         None,  # not rendered
    "aws_appautoscaling_policy":         None,  # not rendered

    # Database
    "aws_rds_cluster":                   ("diagrams.aws.database", "Aurora"),
    "aws_rds_cluster_instance":          ("diagrams.aws.database", "Aurora"),
    "aws_db_instance":                   ("diagrams.aws.database", "RDS"),
    "aws_elasticache_cluster":           ("diagrams.aws.database", "ElastiCache"),
    "aws_elasticache_replication_group": ("diagrams.aws.database", "ElasticacheForRedis"),
    "aws_opensearch_domain":             ("diagrams.aws.analytics", "ElasticsearchService"),
    "aws_elasticsearch_domain":          ("diagrams.aws.analytics", "ElasticsearchService"),

    # Storage
    "aws_s3_bucket":                     ("diagrams.aws.storage", "S3"),
    "aws_s3_bucket_acl":                 None,
    "aws_s3_bucket_cors_configuration":  None,
    "aws_s3_bucket_lifecycle_configuration": None,
    "aws_s3_bucket_notification":        None,
    "aws_s3_bucket_ownership_controls":  None,
    "aws_s3_bucket_policy":              None,

    # Security
    "aws_iam_role":                      ("diagrams.aws.security", "IAMRole"),
    "aws_iam_policy":                    None,  # not rendered
    "aws_iam_policy_attachment":         None,
    "aws_iam_role_policy_attachment":    None,
    "aws_iam_policy_document":           None,
    "aws_acm_certificate":              ("diagrams.aws.security", "ACM"),
    "aws_secretsmanager_secret":        ("diagrams.aws.security", "SecretsManager"),
    "aws_secretsmanager_secret_version": None,
    "aws_kms_key":                      ("diagrams.aws.security", "KMS"),
    "aws_wafv2_web_acl":               ("diagrams.aws.security", "WAF"),
    "aws_security_group":               None,  # used for inference, not rendered

    # DevTools
    "aws_codedeploy_app":               ("diagrams.aws.devtools", "Codedeploy"),
    "aws_codedeploy_deployment_group":  None,  # not rendered, used for edges

    # Management / Monitoring
    "aws_cloudwatch_log_group":         None,  # skipped (noisy)
    "aws_cloudwatch_metric_alarm":      ("diagrams.aws.management", "CloudwatchAlarm"),
    "aws_cloudwatch_event_rule":        None,  # not rendered
    "aws_cloudwatch_event_target":      None,  # not rendered

    # Integration
    "aws_sns_topic":                    ("diagrams.aws.integration", "SimpleNotificationServiceSns"),
    "aws_sqs_queue":                    ("diagrams.aws.integration", "SimpleQueueServiceSqs"),

    # LB internals - inference only
    "aws_lb_target_group":              None,
    "aws_lb_listener":                  None,
    "aws_lb_listener_rule":             None,
    "aws_lambda_permission":            None,

    # Non-AWS - skip entirely
    "archive_file":                     None,
    "null_resource":                    None,
    "null_data_source":                 None,
    "local_file":                       None,
    "cloudflare_zones":                 None,
}

# Types that only exist to drive edge inference, never become nodes
INFERENCE_ONLY = {
    "aws_lb_target_group", "aws_lb_listener", "aws_lb_listener_rule",
    "aws_ecs_task_definition", "aws_security_group", "aws_security_group_rule",
    "aws_codedeploy_deployment_group", "aws_cloudwatch_event_rule",
    "aws_cloudwatch_event_target", "aws_lambda_permission",
}

# Types that become clusters instead of nodes
CLUSTER_TYPES = {"aws_vpc", "aws_subnets", "aws_subnet"}

# Non-AWS types to skip entirely
SKIP_TYPES = {
    "archive_file", "null_resource", "null_data_source",
    "local_file", "cloudflare_zones",
}

# Types always excluded from rendering (config sub-resources, etc.)
ALWAYS_HIDDEN = {
    "aws_s3_bucket_acl", "aws_s3_bucket_cors_configuration",
    "aws_s3_bucket_lifecycle_configuration", "aws_s3_bucket_notification",
    "aws_s3_bucket_ownership_controls", "aws_s3_bucket_policy",
    "aws_iam_policy", "aws_iam_policy_attachment",
    "aws_iam_role_policy_attachment", "aws_iam_policy_document",
    "aws_secretsmanager_secret_version",
    "aws_cloudfront_origin_access_identity",
    "aws_cloudfront_response_headers_policy",
    "aws_appautoscaling_target", "aws_appautoscaling_policy",
    "aws_route53_zone", "aws_availability_zones",
    "aws_lambda_permission",
    "aws_cloudwatch_event_rule", "aws_cloudwatch_event_target",
    "aws_cloudwatch_log_group",
}

# Tier classification for VPC resources
VPC_TIER_MAP = {
    "aws_internet_gateway": Tier.VPC_PUBLIC,
    "aws_nat_gateway": Tier.VPC_PUBLIC,
    "aws_lb": Tier.VPC_PUBLIC,
    "aws_alb": Tier.VPC_PUBLIC,
    "aws_ecs_cluster": Tier.VPC_APP,
    "aws_ecs_service": Tier.VPC_APP,
    "aws_lambda_function": Tier.VPC_APP,
    "aws_instance": Tier.VPC_APP,
    "aws_db_instance": Tier.VPC_DATA,
    "aws_rds_cluster": Tier.VPC_DATA,
    "aws_rds_cluster_instance": Tier.VPC_DATA,
    "aws_elasticache_cluster": Tier.VPC_DATA,
    "aws_elasticache_replication_group": Tier.VPC_DATA,
    "aws_opensearch_domain": Tier.VPC_DATA,
    "aws_elasticsearch_domain": Tier.VPC_DATA,
}

EXTERNAL_TYPES = {
    "aws_route53_record", "aws_cloudfront_distribution",
    "aws_api_gateway_rest_api",
}

# Section definitions for non-VPC resources: (label, resource_types, color)
# These resources get their own full-width section below the VPC cluster.
# Order matters: sections that connect to VPC/CDN should be near the top
# to minimise edge routing distance.
SECTION_DEFS = [
    ("CDN", {"aws_cloudfront_distribution"}, "#9C27B0"),
    ("Storage", {"aws_s3_bucket"}, "#FF9800"),
    ("Lambda Functions", {"aws_lambda_function"}, "#FF6F00"),
    ("DNS", {"aws_route53_record"}, "#4CAF50"),
    ("API Gateway", {"aws_api_gateway_rest_api"}, "#2196F3"),
]

# Resource types that always get their own section outside the VPC
SECTION_RESOURCE_TYPES: set[str] = set()
for _label, _types, _color in SECTION_DEFS:
    SECTION_RESOURCE_TYPES.update(_types)

# Optional resource categories - hidden by default, shown with --show-* flags
OPTIONAL_RESOURCE_CATEGORIES = {
    "show_iam": {"aws_iam_role"},
    "show_monitoring": {"aws_cloudwatch_metric_alarm", "aws_sns_topic"},
    "show_security": {"aws_acm_certificate", "aws_secretsmanager_secret", "aws_kms_key", "aws_wafv2_web_acl"},
    "show_cicd": {"aws_codedeploy_app", "aws_sqs_queue"},
}


def classify_tier(res: "Resource", containment: dict[str, str], vpc_addrs: set[str]) -> Tier:
    """Classify a resource into a layout tier."""
    if res.resource_type in EXTERNAL_TYPES:
        return Tier.EXTERNAL

    # Check if inside VPC
    parent = containment.get(res.address)
    in_vpc = (parent and parent in vpc_addrs)
    if not in_vpc:
        # Check grandparent (ECS service inside ECS cluster inside VPC)
        grandparent = containment.get(parent) if parent else None
        in_vpc = (grandparent and grandparent in vpc_addrs)

    if in_vpc:
        return VPC_TIER_MAP.get(res.resource_type, Tier.VPC_APP)

    return Tier.EXTERNAL


# Node class cache
_class_cache: dict[tuple[str, str], type] = {}


def get_node_class(module_path: str, class_name: str) -> type:
    key = (module_path, class_name)
    if key not in _class_cache:
        mod = importlib.import_module(module_path)
        _class_cache[key] = getattr(mod, class_name)
    return _class_cache[key]


def resolve_lb_class(attrs: dict) -> tuple[str, str]:
    lb_type = attrs.get("load_balancer_type", "application")
    if lb_type == "network":
        return ("diagrams.aws.network", "ElbNetworkLoadBalancer")
    return ("diagrams.aws.network", "ElbApplicationLoadBalancer")


# ---------------------------------------------------------------------------
# State file parser
# ---------------------------------------------------------------------------

def parse_state(config: Config) -> tuple[list[Resource], dict[str, Resource], dict[str, Resource]]:
    """Parse a Terraform state file and return resources + indexes."""
    with open(config.state_file_path) as f:
        state = json.load(f)

    version = state.get("version")
    if version != 4:
        log.warning(f"State file version is {version}, expected 4. Parsing may not work correctly.")

    resources: list[Resource] = []
    id_index: dict[str, Resource] = {}   # aws_id -> Resource
    arn_index: dict[str, Resource] = {}  # arn -> Resource

    for res_block in state.get("resources", []):
        rtype = res_block.get("type", "")
        mode = res_block.get("mode", "managed")

        if rtype in SKIP_TYPES:
            continue
        if rtype in config.exclude_types:
            continue

        module = res_block.get("module", "")

        for instance in res_block.get("instances", []):
            attrs = instance.get("attributes", {})
            index_key = instance.get("index_key")

            # Build address
            base = f"{rtype}.{res_block['name']}"
            if module:
                base = f"{module}.{base}"
            if index_key is not None:
                if isinstance(index_key, str):
                    base += f'["{index_key}"]'
                else:
                    base += f"[{index_key}]"

            # Derive label
            label = _derive_label(res_block, attrs, index_key)

            aws_id = attrs.get("id", "")
            arn = attrs.get("arn", "")

            res = Resource(
                address=base,
                resource_type=rtype,
                name=res_block["name"],
                module=module,
                mode=mode,
                attributes=attrs,
                dependencies=instance.get("dependencies", []),
                aws_id=aws_id,
                arn=arn,
                label=label,
            )
            resources.append(res)

            if aws_id:
                id_index[aws_id] = res
            if arn:
                arn_index[arn] = res

    log.info(
        f"Parsed {len(resources)} resource instances "
        f"({len(set(r.resource_type for r in resources))} types, "
        f"{sum(1 for r in resources if r.mode == 'managed')} managed, "
        f"{sum(1 for r in resources if r.mode == 'data')} data)"
    )
    return resources, id_index, arn_index


def _derive_label(res_block: dict, attrs: dict, index_key: Any) -> str:
    """Pick the best human-readable label for a resource."""
    tags = attrs.get("tags") or attrs.get("tags_all") or {}
    if isinstance(tags, dict) and tags.get("Name"):
        name = tags["Name"]
    elif attrs.get("name"):
        name = attrs["name"]
    elif attrs.get("function_name"):
        name = attrs["function_name"]
    elif isinstance(index_key, str):
        name = index_key
    else:
        name = res_block.get("name", "unknown")

    # Shorten common prefixes for readability
    parts = name.split("-")
    if len(parts) > 3:
        name = "-".join(parts[-2:])

    # Strip Route53 domain suffix - show only subdomain
    if res_block.get("type") == "aws_route53_record":
        # Remove trailing dot and common domain suffixes
        name = name.rstrip(".")
        for suffix in (".com", ".co.uk", ".net", ".org", ".io"):
            dot_suffix = suffix.lstrip(".")
            # Strip "subdomain.example.com" down to "subdomain"
            parts = name.rsplit(".", 2)
            if len(parts) >= 2 and parts[-1] in ("com", "co", "net", "org", "io", "uk"):
                name = parts[0] if len(parts) == 2 else ".".join(parts[:-2])
                if not name:
                    name = parts[-2] if len(parts) >= 2 else name
                break

    # Hard cap at 30 characters
    if len(name) > 30:
        name = name[:27] + "..."

    return name


def deduplicate_route53(resources: list[Resource]) -> list[Resource]:
    """Deduplicate Route53 records that share the same DNS name across hosted zones.

    The same DNS record often appears in multiple hosted zones (e.g. public + private).
    Keep only one per unique DNS name to avoid cluttering the diagram.
    """
    seen_dns: dict[str, Resource] = {}
    deduped: list[Resource] = []
    for res in resources:
        if res.resource_type == "aws_route53_record":
            dns_name = res.attributes.get("name", "").rstrip(".")
            if dns_name in seen_dns:
                log.debug(f"Dedup Route53: skipping {res.address} (same name as {seen_dns[dns_name].address})")
                continue
            seen_dns[dns_name] = res
        deduped.append(res)
    return deduped


# ---------------------------------------------------------------------------
# Relationship inference
# ---------------------------------------------------------------------------

@dataclass
class Edge:
    source: str   # resource address
    target: str   # resource address
    label: str = ""
    color: str = "#2196F3"
    style: str = "bold"


def resolve_relationships(
    resources: list[Resource],
    id_index: dict[str, Resource],
    arn_index: dict[str, Resource],
) -> tuple[dict[str, str], list[Edge]]:
    """Resolve containment (clustering) and edges (traffic flow)."""

    by_type: dict[str, list[Resource]] = defaultdict(list)
    for r in resources:
        by_type[r.resource_type].append(r)

    id_to_addr = {r.aws_id: r.address for r in resources if r.aws_id}
    arn_to_addr = {r.arn: r.address for r in resources if r.arn}

    containment: dict[str, str] = {}  # child_addr -> parent_addr
    edges: list[Edge] = []

    # --- Containment ---

    # Find the VPC(s)
    vpcs = by_type.get("aws_vpc", [])
    vpc_ids = {v.aws_id: v.address for v in vpcs}

    # Resources with vpc_id -> inside VPC
    for res in resources:
        if res.resource_type in CLUSTER_TYPES:
            continue
        vpc_id = res.attributes.get("vpc_id")
        if vpc_id and vpc_id in vpc_ids:
            containment[res.address] = vpc_ids[vpc_id]

    # ECS services -> ECS clusters (via cluster ARN)
    for svc in by_type.get("aws_ecs_service", []):
        cluster_arn = svc.attributes.get("cluster", "")
        for ecs_cluster in by_type.get("aws_ecs_cluster", []):
            if ecs_cluster.arn == cluster_arn or ecs_cluster.aws_id == cluster_arn:
                containment[svc.address] = ecs_cluster.address
                break

    # ECS cluster -> VPC: infer from the ECS service's subnets or the SG's vpc_id
    for ecs_cluster in by_type.get("aws_ecs_cluster", []):
        if ecs_cluster.address in containment:
            continue
        # Find an ECS service in this cluster and use its network config
        for svc in by_type.get("aws_ecs_service", []):
            if containment.get(svc.address) == ecs_cluster.address:
                # Check service's security group for vpc_id
                net_config = svc.attributes.get("network_configuration", [])
                if net_config:
                    sgs = net_config[0].get("security_groups", [])
                    for sg_id in sgs:
                        sg_res = id_index.get(sg_id)
                        if sg_res:
                            sg_vpc = sg_res.attributes.get("vpc_id")
                            if sg_vpc and sg_vpc in vpc_ids:
                                containment[ecs_cluster.address] = vpc_ids[sg_vpc]
                                break
                break

    # LB -> VPC
    for lb in by_type.get("aws_lb", []):
        vpc_id = lb.attributes.get("vpc_id")
        if vpc_id and vpc_id in vpc_ids and lb.address not in containment:
            containment[lb.address] = vpc_ids[vpc_id]

    # Resources -> VPC via security group's vpc_id (catches RDS, ElastiCache, etc.)
    for res in resources:
        if res.address in containment:
            continue
        sg_ids = (
            res.attributes.get("vpc_security_group_ids")
            or res.attributes.get("security_group_ids")
            or []
        )
        for sg_id in sg_ids:
            sg_res = id_index.get(sg_id)
            if sg_res:
                sg_vpc = sg_res.attributes.get("vpc_id")
                if sg_vpc and sg_vpc in vpc_ids:
                    containment[res.address] = vpc_ids[sg_vpc]
                    break

    # Resources -> VPC via dependency references (fallback for resources without SG)
    vpc_dep_patterns = {addr: vpc_addr for vpc_id, vpc_addr in vpc_ids.items()
                        for addr_prefix in [vpc_addr]
                        for addr in [addr_prefix]}
    for res in resources:
        if res.address in containment:
            continue
        for dep in res.dependencies:
            for vpc in vpcs:
                # dependency looks like "module.base.data.aws_vpc.vpc-dep"
                vpc_type_name = f"aws_vpc.{vpc.name}"
                if vpc_type_name in dep:
                    containment[res.address] = vpc.address
                    break
            if res.address in containment:
                break

    # --- Edges ---

    # 1. CloudFront -> S3 origins
    for cf in by_type.get("aws_cloudfront_distribution", []):
        for origin in cf.attributes.get("origin", []):
            domain = origin.get("domain_name", "")
            for s3 in by_type.get("aws_s3_bucket", []):
                bucket = s3.attributes.get("bucket", "")
                bucket_domain = s3.attributes.get("bucket_regional_domain_name", "")
                alt_domain = f"{bucket}.s3.{s3.attributes.get('region', '')}.amazonaws.com"
                if domain and domain in (bucket_domain, alt_domain, f"{bucket}.s3.amazonaws.com"):
                    edges.append(Edge(cf.address, s3.address, "S3 Origin", "#FF9800", "bold"))
                    log.debug(f"Edge: CloudFront -> S3 ({bucket})")

    # 2. CloudFront -> Lambda@Edge
    for cf in by_type.get("aws_cloudfront_distribution", []):
        for lam in by_type.get("aws_lambda_function", []):
            fname = lam.attributes.get("function_name", "")
            # Lambda@Edge functions typically referenced in CloudFront behaviors
            # Check if lambda is in CF's dependencies
            for dep in cf.dependencies:
                if lam.name in dep or (isinstance(lam.attributes.get("function_name"), str) and lam.attributes["function_name"] in dep):
                    edges.append(Edge(cf.address, lam.address, "Lambda@Edge", "#FF9800", "dashed"))
                    log.debug(f"Edge: CloudFront -> Lambda ({fname})")
                    break

    # 3. Route53 -> CloudFront / ALB
    for r53 in by_type.get("aws_route53_record", []):
        record_name = r53.attributes.get("name", "")
        # Match against CloudFront aliases
        for cf in by_type.get("aws_cloudfront_distribution", []):
            aliases = cf.attributes.get("aliases", []) or []
            cf_domain = cf.attributes.get("domain_name", "")
            if record_name.rstrip(".") in [a.rstrip(".") for a in aliases]:
                edges.append(Edge(r53.address, cf.address, "DNS", "#4CAF50", "dashed"))
                log.debug(f"Edge: Route53 ({record_name}) -> CloudFront")
                break
        # Match against ALB DNS
        for lb in by_type.get("aws_lb", []):
            lb_dns = lb.attributes.get("dns_name", "")
            # Check if Route53 record's alias target matches
            alias_blocks = r53.attributes.get("alias", []) or []
            for alias in alias_blocks:
                if isinstance(alias, dict) and lb_dns and alias.get("name", "").rstrip(".") == lb_dns.rstrip("."):
                    edges.append(Edge(r53.address, lb.address, "DNS", "#4CAF50", "dashed"))
                    log.debug(f"Edge: Route53 ({record_name}) -> ALB")

    # 4. ALB -> ECS (via listener rule -> target group -> ECS service)
    # Build target_group_arn -> ecs_service mapping
    tg_to_svc: dict[str, str] = {}
    for svc in by_type.get("aws_ecs_service", []):
        for lb_conf in svc.attributes.get("load_balancer", []):
            tg_arn = lb_conf.get("target_group_arn", "")
            if tg_arn:
                tg_to_svc[tg_arn] = svc.address

    # Build listener_arn -> lb mapping (from data source listeners)
    listener_to_lb: dict[str, str] = {}
    for listener in by_type.get("aws_lb_listener", []):
        lb_arn = listener.attributes.get("load_balancer_arn", "")
        listener_arn = listener.arn or listener.aws_id
        if lb_arn and listener_arn:
            # Find the LB resource by ARN
            for lb in by_type.get("aws_lb", []):
                if lb.arn == lb_arn or lb.aws_id == lb_arn:
                    listener_to_lb[listener_arn] = lb.address
                    break

    # Trace: listener rule -> target group -> ECS, and listener rule -> listener -> LB
    for rule in by_type.get("aws_lb_listener_rule", []):
        listener_arn = rule.attributes.get("listener_arn", "")
        lb_addr = listener_to_lb.get(listener_arn)
        for action in rule.attributes.get("action", []):
            tg_arn = action.get("target_group_arn", "")
            svc_addr = tg_to_svc.get(tg_arn)
            if lb_addr and svc_addr:
                edges.append(Edge(lb_addr, svc_addr, "HTTP/HTTPS", "#2196F3", "bold"))
                log.debug(f"Edge: ALB -> ECS Service")

    # 5. CodeDeploy -> ECS (via deployment group dependencies)
    for dg in by_type.get("aws_codedeploy_deployment_group", []):
        for dep in dg.dependencies:
            for svc in by_type.get("aws_ecs_service", []):
                # dependency addresses look like "module.ecs.aws_ecs_service.lb_service"
                svc_type_name = f"{svc.resource_type}.{svc.name}"
                if svc_type_name in dep:
                    # Find the codedeploy_app for this deployment group
                    for app in by_type.get("aws_codedeploy_app", []):
                        edges.append(Edge(app.address, svc.address, "Deploy", "#9C27B0", "dashed"))
                        log.debug(f"Edge: CodeDeploy -> ECS Service")
                    break

    # 6. CloudWatch alarms -> ECS (via alarm dimensions or dependencies)
    for alarm in by_type.get("aws_cloudwatch_metric_alarm", []):
        for dep in alarm.dependencies:
            for svc in by_type.get("aws_ecs_service", []):
                svc_type_name = f"{svc.resource_type}.{svc.name}"
                if svc_type_name in dep:
                    edges.append(Edge(alarm.address, svc.address, "Alarm", "#F44336", "dotted"))
                    log.debug(f"Edge: CloudWatch Alarm -> ECS Service")
                    break

    # 7. CloudWatch alarms -> SNS (via alarm_actions containing SNS ARNs)
    for alarm in by_type.get("aws_cloudwatch_metric_alarm", []):
        for action_arn in alarm.attributes.get("alarm_actions", []):
            sns_res = arn_to_addr.get(action_arn)
            if sns_res:
                edges.append(Edge(alarm.address, sns_res, "Notify", "#F44336", "dotted"))
                log.debug(f"Edge: CloudWatch Alarm -> SNS Topic ({action_arn})")

    # 8. ECS -> Databases (security group rule based - for services with DBs)
    sg_to_resources: dict[str, list[str]] = defaultdict(list)
    for res in resources:
        sgs = (
            res.attributes.get("security_groups")
            or res.attributes.get("vpc_security_group_ids")
            or res.attributes.get("security_group_ids")
            or []
        )
        # Also check network_configuration for ECS
        net_config = res.attributes.get("network_configuration", [])
        if net_config and isinstance(net_config, list) and net_config:
            sgs = sgs + (net_config[0].get("security_groups", []) or [])
        for sg_id in sgs:
            sg_to_resources[sg_id].append(res.address)

    DB_PORTS = {3306: "MySQL", 5432: "PostgreSQL", 6379: "Redis", 9200: "OpenSearch"}
    addr_to_resource = {r.address: r for r in resources}
    for sg in by_type.get("aws_security_group", []):
        for rule in sg.attributes.get("ingress", []):
            to_port = rule.get("to_port")
            source_sgs = rule.get("security_groups", [])
            if to_port in DB_PORTS and source_sgs:
                for src_sg in source_sgs:
                    for src_addr in sg_to_resources.get(src_sg, []):
                        for tgt_addr in sg_to_resources.get(sg.aws_id, []):
                            if src_addr != tgt_addr:
                                label = DB_PORTS[to_port]
                                tgt_res = addr_to_resource.get(tgt_addr)
                                if tgt_res:
                                    engine = tgt_res.attributes.get("engine", "")
                                    if "aurora" in engine:
                                        label = f"Aurora {label}"
                                edges.append(Edge(src_addr, tgt_addr, label, "#2196F3", "dashed"))

    # 9. ECS -> S3 (via task definition environment variables referencing bucket names)
    s3_buckets_by_name: dict[str, str] = {}
    for s3 in by_type.get("aws_s3_bucket", []):
        bucket_name = s3.attributes.get("bucket", "")
        if bucket_name:
            s3_buckets_by_name[bucket_name] = s3.address

    for task_def in by_type.get("aws_ecs_task_definition", []):
        container_defs = task_def.attributes.get("container_definitions", "")
        if isinstance(container_defs, str) and container_defs:
            try:
                containers = json.loads(container_defs)
            except json.JSONDecodeError:
                continue
        elif isinstance(container_defs, list):
            containers = container_defs
        else:
            continue

        # Find ECS services that use this task definition (via dependencies)
        matching_services = []
        for svc in by_type.get("aws_ecs_service", []):
            for dep in svc.dependencies:
                td_ref = f"{task_def.resource_type}.{task_def.name}"
                if td_ref in dep:
                    matching_services.append(svc)
                    break

        # Check env vars for bucket names
        for container in containers:
            for env in (container.get("environment") or []):
                value = env.get("value", "")
                if value in s3_buckets_by_name:
                    s3_addr = s3_buckets_by_name[value]
                    for svc in matching_services:
                        edges.append(Edge(svc.address, s3_addr, "S3", "#FF9800", "dashed"))
                        log.debug(f"Edge: ECS -> S3 ({value})")

    # Deduplicate edges
    seen: set[tuple[str, str]] = set()
    unique_edges: list[Edge] = []
    for e in edges:
        key = (e.source, e.target)
        if key not in seen:
            seen.add(key)
            unique_edges.append(e)

    log.info(f"Resolved {len(containment)} containment relationships, {len(unique_edges)} edges")
    return containment, unique_edges


# ---------------------------------------------------------------------------
# Diagram builder
# ---------------------------------------------------------------------------

def should_render(res: Resource, config: Config) -> bool:
    """Decide if a resource should appear as a node in the diagram."""
    if res.resource_type in SKIP_TYPES:
        return False
    if res.resource_type in ALWAYS_HIDDEN:
        return False
    if res.resource_type in INFERENCE_ONLY:
        return False
    if res.resource_type in CLUSTER_TYPES:
        return False
    if res.resource_type in config.exclude_types:
        return False
    if not config.show_all:
        for toggle_field, type_set in OPTIONAL_RESOURCE_CATEGORIES.items():
            if res.resource_type in type_set and not getattr(config, toggle_field):
                return False

    mapping = RESOURCE_MAP.get(res.resource_type)
    if mapping is None and res.resource_type not in RESOURCE_MAP:
        # Unknown type - render with fallback
        return True
    if mapping is None:
        return False

    return True


def make_node(res: Resource) -> Any:
    """Create a diagrams Node for a resource."""
    mapping = RESOURCE_MAP.get(res.resource_type)

    if res.resource_type == "aws_lb":
        mapping = resolve_lb_class(res.attributes)

    if mapping is None:
        # Fallback for unknown types
        mapping = ("diagrams.aws.general", "General")

    module_path, class_name = mapping
    NodeClass = get_node_class(module_path, class_name)

    label = res.label
    if res.mode == "data":
        label = f"{label}\n(shared)"

    return NodeClass(label)


def build_diagram(
    config: Config,
    resources: list[Resource],
    id_index: dict[str, Resource],
    arn_index: dict[str, Resource],
    containment: dict[str, str],
    edges: list[Edge],
) -> str:
    """Build the diagram and return the output file path.

    Layout: VPC is the main full-width section at top, with other logical
    groups (CDN, Lambda, DNS, Storage, etc.) as separate full-width sections
    stacked below.
    """
    from diagrams import Diagram, Cluster, Edge as DEdge, getdiagram

    by_type: dict[str, list[Resource]] = defaultdict(list)
    for r in resources:
        by_type[r.resource_type].append(r)

    # Determine diagram name from state tags if not provided
    name = config.diagram_name
    if not name:
        for vpc in by_type.get("aws_vpc", []):
            tags = vpc.attributes.get("tags", {}) or {}
            name = tags.get("Name", "")
            if name:
                break
        if not name:
            name = "AWS Architecture"

    # Classify renderable resources into tiers
    vpcs = by_type.get("aws_vpc", [])
    vpc_addrs = {v.address for v in vpcs}

    # Deduplicate Route53 records
    resources = deduplicate_route53(resources)

    # Classify resources: VPC-contained vs section-based
    # vpc_addr -> {tier -> [resources]}
    vpc_tier_resources: dict[str, dict[Tier, list[Resource]]] = defaultdict(lambda: defaultdict(list))
    non_vpc_resources: list[Resource] = []

    for res in resources:
        if not should_render(res, config):
            continue

        # Section types always go outside VPC into their own group
        if res.resource_type in SECTION_RESOURCE_TYPES:
            non_vpc_resources.append(res)
            continue

        tier = classify_tier(res, containment, vpc_addrs)
        if tier == Tier.EXTERNAL:
            non_vpc_resources.append(res)
        else:
            # Find which VPC this resource belongs to
            parent = containment.get(res.address)
            vpc_addr = None
            if parent in vpc_addrs:
                vpc_addr = parent
            elif parent:
                grandparent = containment.get(parent)
                if grandparent in vpc_addrs:
                    vpc_addr = grandparent
            if vpc_addr:
                vpc_tier_resources[vpc_addr][tier].append(res)
            else:
                non_vpc_resources.append(res)

    # Group non-VPC resources into logical sections
    sections: list[tuple[str, list[Resource], str]] = []
    assigned: set[str] = set()
    for label, types, color in SECTION_DEFS:
        section_resources = [r for r in non_vpc_resources if r.resource_type in types]
        if section_resources:
            sections.append((label, section_resources, color))
            for r in section_resources:
                assigned.add(r.address)

    remaining = [r for r in non_vpc_resources if r.address not in assigned]
    if remaining:
        sections.append(("Other Services", remaining, "#666666"))

    nodes: dict[str, Any] = {}  # address -> diagram node

    # --- Precompute section connectivity for connection-aware packing ---
    # Map resource addresses to their SECTION_DEFS index
    _addr_to_secdef: dict[str, int] = {}
    for _sd_idx, (_sd_label, _sd_types, _sd_color) in enumerate(SECTION_DEFS):
        for res in non_vpc_resources:
            if res.resource_type in _sd_types:
                _addr_to_secdef[res.address] = _sd_idx

    # Map section labels to SECTION_DEFS index for lookup during packing
    _label_to_secdef: dict[str, int] = {lbl: i for i, (lbl, _, _) in enumerate(SECTION_DEFS)}

    # Build VPC address set and section-level connectivity
    _vpc_addrs: set[str] = set()
    for vpc in vpcs:
        _vpc_addrs.add(vpc.address)
        for tier_resources in vpc_tier_resources.get(vpc.address, {}).values():
            for res in tier_resources:
                _vpc_addrs.add(res.address)

    _secdef_connects_vpc: set[int] = set()  # SECTION_DEFS indices that connect to VPC
    _secdef_from_vpc: set[int] = set()     # sections where VPC is edge source
    _secdef_to_vpc: set[int] = set()       # sections where section is edge source to VPC
    _secdef_connects: dict[int, set[int]] = {}  # SECTION_DEFS idx -> connected indices
    for edge in edges:
        src_in_vpc = edge.source in _vpc_addrs
        tgt_in_vpc = edge.target in _vpc_addrs
        src_sd = _addr_to_secdef.get(edge.source)
        tgt_sd = _addr_to_secdef.get(edge.target)
        if src_in_vpc and tgt_sd is not None:
            _secdef_connects_vpc.add(tgt_sd)
            _secdef_from_vpc.add(tgt_sd)
        if tgt_in_vpc and src_sd is not None:
            _secdef_connects_vpc.add(src_sd)
            _secdef_to_vpc.add(src_sd)
        if src_sd is not None and tgt_sd is not None and src_sd != tgt_sd:
            _secdef_connects.setdefault(src_sd, set()).add(tgt_sd)
            _secdef_connects.setdefault(tgt_sd, set()).add(src_sd)

    # --- Classify sections as side (right of VPC) or full-width (below) ---
    # Count active VPC tiers
    _active_tier_vals: list[Tier] = []
    for _tv in (Tier.VPC_PUBLIC, Tier.VPC_APP, Tier.VPC_DATA):
        for _vtr in vpc_tier_resources.values():
            if _vtr.get(_tv):
                _active_tier_vals.append(_tv)
                break

    def _vpc_proximity(sd_idx):
        """Lower = closer to VPC. For ordering side sections top-to-bottom."""
        if sd_idx is None:
            return 99
        if sd_idx in _secdef_from_vpc:
            return 0  # VPC sends traffic to this section
        if sd_idx in _secdef_to_vpc:
            return 1  # This section sends traffic to VPC
        if sd_idx in _secdef_connects_vpc:
            return 1
        return 2  # No direct VPC connection

    _sec_with_sd = [(s, _label_to_secdef.get(s[0])) for s in sections]

    if not _active_tier_vals:
        # No VPC — all sections become fullwidth, grid packing handles layout
        side_sections: list[tuple[str, list, str]] = []
        fullwidth_sections: list[tuple[str, list, str]] = [s for s, _ in _sec_with_sd]
    else:
        # Compute max VPC tier width for side eligibility threshold
        _max_tier_width = 0
        for _vtr in vpc_tier_resources.values():
            for _tv in (Tier.VPC_PUBLIC, Tier.VPC_APP, Tier.VPC_DATA):
                _max_tier_width = max(_max_tier_width, len(_vtr.get(_tv, [])))
        _side_threshold = max(_max_tier_width, 3)

        # Eligible: small enough AND has VPC edges
        _side_eligible_set = set()
        _side_eligible = []
        _forced_fw = []
        for _item in _sec_with_sd:
            _s, _sd = _item
            if (len(_s[1]) <= _side_threshold
                    and _sd is not None and _sd in _secdef_connects_vpc):
                _side_eligible.append(_item)
                _side_eligible_set.add(id(_item))
            else:
                _forced_fw.append(_item)

        # Take up to N_tiers from eligible (smallest first), rest → fullwidth
        _side_eligible.sort(key=lambda x: len(x[0][1]))
        _n_side = min(len(_active_tier_vals), len(_side_eligible))
        _side_raw = _side_eligible[:_n_side]
        _fullwidth_raw = _side_eligible[_n_side:] + _forced_fw
        # Order side sections by VPC proximity (closest to VPC = top)
        _side_raw.sort(key=lambda x: _vpc_proximity(x[1]))
        side_sections = [s for s, _ in _side_raw]
        fullwidth_sections = [s for s, _ in _fullwidth_raw]

    log.debug(f"Layout: {len(side_sections)} side sections, "
              f"{len(fullwidth_sections)} full-width sections")

    graph_attr = {
        "fontsize": "14",
        "bgcolor": "white",
        "pad": "1.5",
        "nodesep": "1.2",
        "ranksep": "1.0",
        "splines": "ortho",
        "newrank": "true",
        "forcelabels": "true",
    }

    vpc_count = sum(len(r) for tiers in vpc_tier_resources.values() for r in tiers.values())
    section_count = sum(len(s[1]) for s in sections)
    log.info(f"Rendering {vpc_count + section_count} nodes "
             f"({vpc_count} in VPC, {section_count} in {len(sections)} sections)")

    with Diagram(
        name,
        filename=config.output_filename,
        outformat=config.output_format,
        direction=config.direction,
        show=False,
        graph_attr=graph_attr,
    ):
        # === VPC section (full width, centre stage) ===
        vpc_anchor_addr = None
        for vpc in vpcs:
            tier_map = vpc_tier_resources.get(vpc.address, {})
            if not any(tier_map.values()):
                continue

            cidr = vpc.attributes.get("cidr_block", "")
            vpc_label = f"VPC: {vpc.label}"
            if cidr:
                vpc_label += f"\n({cidr})"

            with Cluster(vpc_label, graph_attr={
                "style": "dashed", "color": "#1565C0", "fontcolor": "#1565C0",
                "margin": "20",
            }):
                # --- Public subnet tier ---
                public_resources = tier_map.get(Tier.VPC_PUBLIC, [])
                if public_resources:
                    with Cluster("Public Subnet", graph_attr={
                        "style": "dashed", "color": "#4CAF50", "fontcolor": "#4CAF50",
                        "margin": "16",
                    }):
                        for res in public_resources:
                            node = make_node(res)
                            nodes[res.address] = node

                # --- Application tier ---
                app_resources = tier_map.get(Tier.VPC_APP, [])
                if app_resources:
                    ecs_clusters = [r for r in app_resources if r.resource_type == "aws_ecs_cluster"]
                    ecs_services = [r for r in app_resources if r.resource_type == "aws_ecs_service"]
                    other_app = [r for r in app_resources
                                 if r.resource_type not in ("aws_ecs_cluster", "aws_ecs_service")]

                    with Cluster("Private Subnet - Application", graph_attr={
                        "style": "dashed", "color": "#FF6F00", "fontcolor": "#FF6F00",
                        "margin": "16",
                    }):
                        # ECS clusters with nested services
                        for ecs_cluster in ecs_clusters:
                            cluster_label = f"ECS: {ecs_cluster.label}"
                            with Cluster(cluster_label, graph_attr={
                                "style": "rounded", "color": "#FF6F00", "fontcolor": "#FF6F00",
                                "margin": "12",
                            }):
                                ecs_node = make_node(ecs_cluster)
                                nodes[ecs_cluster.address] = ecs_node

                                for svc in ecs_services:
                                    if containment.get(svc.address) == ecs_cluster.address:
                                        svc_node = make_node(svc)
                                        nodes[svc.address] = svc_node

                        # ECS services not matched to a cluster
                        for svc in ecs_services:
                            if svc.address not in nodes:
                                svc_node = make_node(svc)
                                nodes[svc.address] = svc_node

                        # Other app-tier resources (EC2, etc.)
                        for res in other_app:
                            node = make_node(res)
                            nodes[res.address] = node

                # --- Data tier ---
                data_resources = tier_map.get(Tier.VPC_DATA, [])
                if data_resources:
                    with Cluster("Private Subnet - Data", graph_attr={
                        "style": "dashed", "color": "#1565C0", "fontcolor": "#1565C0",
                        "margin": "16",
                    }):
                        for res in data_resources:
                            node = make_node(res)
                            nodes[res.address] = node

                # Use the lowest VPC tier node as anchor so sections
                # start below the entire VPC, not beside the data tier
                if not vpc_anchor_addr:
                    for tier_pick in (Tier.VPC_DATA, Tier.VPC_APP, Tier.VPC_PUBLIC):
                        tier_nodes = tier_map.get(tier_pick, [])
                        if tier_nodes:
                            vpc_anchor_addr = tier_nodes[0].address
                            break

        # === Non-VPC sections (grid layout below VPC) ===
        # Track section membership for cross-section edge handling
        VPC_SECTION_ID = 0
        resource_section: dict[str, int] = {}
        # Tag all VPC resources
        for vpc in vpcs:
            tier_map = vpc_tier_resources.get(vpc.address, {})
            for tier_resources in tier_map.values():
                for res in tier_resources:
                    resource_section[res.address] = VPC_SECTION_ID

        # --- Grid layout for fullwidth sections ---
        # Column span heuristic: 1 node=1col, 2-4 nodes=2cols, 5+=4cols
        MAX_GRID_COLS = 4

        def _section_col_span(sec_resources):
            n = len(sec_resources)
            if n <= 1:
                return 1
            if n <= 4:
                return 2
            return 4

        # Pack only fullwidth sections into grid rows
        _fw_grid_rows: list[list[tuple[str, list, str]]] = []
        _fw_row: list[tuple[str, list, str]] = []
        _fw_width = 0
        _fw_placed: set[int] = set()
        for _section in fullwidth_sections:
            _cols = _section_col_span(_section[1])
            _sd_idx = _label_to_secdef.get(_section[0])
            _has_conn = (_sd_idx is not None and (
                _sd_idx in _secdef_connects_vpc
                or bool(_secdef_connects.get(_sd_idx, set()) & _fw_placed)
            ))
            if (_fw_width + _cols > MAX_GRID_COLS and _fw_row) or (not _has_conn and _fw_row):
                _fw_grid_rows.append(_fw_row)
                _fw_row = [_section]
                _fw_width = _cols
            else:
                _fw_row.append(_section)
                _fw_width += _cols
            if _sd_idx is not None:
                _fw_placed.add(_sd_idx)
        if _fw_row:
            _fw_grid_rows.append(_fw_row)

        # Render side sections first (DOT ordering hint: right of VPC)
        _section_idx = 0
        for (section_label, section_resources, color) in side_sections:
            _section_idx += 1
            with Cluster(section_label, graph_attr={
                "style": "dashed", "color": color, "fontcolor": color,
                "fontsize": "12", "margin": "20",
            }):
                for res in section_resources:
                    node = make_node(res)
                    nodes[res.address] = node
                    resource_section[res.address] = _section_idx

        # Render fullwidth sections row by row
        for _fw_r in _fw_grid_rows:
            for (section_label, section_resources, color) in _fw_r:
                _section_idx += 1
                with Cluster(section_label, graph_attr={
                    "style": "dashed", "color": color, "fontcolor": color,
                    "fontsize": "12", "margin": "20",
                }):
                    for res in section_resources:
                        node = make_node(res)
                        nodes[res.address] = node
                        resource_section[res.address] = _section_idx

        # === Layout constraints ===
        dot = getdiagram().dot

        # Force VPC tiers onto separate ranks, pairing each tier with a
        # side section so VPC sits on the left and side sections stack on
        # the right at matching heights.
        _side_tier_idx = 0
        for vpc in vpcs:
            tier_map = vpc_tier_resources.get(vpc.address, {})
            _tier_anchors = []
            for tier_val in (Tier.VPC_PUBLIC, Tier.VPC_APP, Tier.VPC_DATA):
                _tier_resources = tier_map.get(tier_val, [])
                _tier_nodeids = [nodes[r.address].nodeid for r in _tier_resources
                                 if r.address in nodes]
                # Pair a side section with this VPC tier
                if _tier_nodeids and _side_tier_idx < len(side_sections):
                    _, _side_res, _ = side_sections[_side_tier_idx]
                    for res in _side_res:
                        if res.address in nodes:
                            _tier_nodeids.append(nodes[res.address].nodeid)
                    _side_tier_idx += 1
                if _tier_nodeids:
                    with dot.subgraph() as s:
                        s.attr(rank="same")
                        for nid in _tier_nodeids:
                            s.node(nid)
                    _tier_anchors.append(_tier_nodeids[0])
            # Enforce vertical order: public -> app -> data
            for i in range(len(_tier_anchors) - 1):
                dot.edge(_tier_anchors[i], _tier_anchors[i + 1],
                         style="invis", weight="100")

        # Full-width sections: per-row rank=same + chain from VPC
        _fw_row_anchors: list[str] = []
        for _fw_r in _fw_grid_rows:
            _row_nodeids: list[str] = []
            _row_first = None
            for _, _fw_res, _ in _fw_r:
                for res in _fw_res:
                    if res.address in nodes:
                        _row_nodeids.append(nodes[res.address].nodeid)
                        if _row_first is None:
                            _row_first = nodes[res.address].nodeid
            if _row_nodeids:
                with dot.subgraph() as s:
                    s.attr(rank="same")
                    for nid in _row_nodeids:
                        s.node(nid)
                if _row_first:
                    _fw_row_anchors.append(_row_first)

        # Chain: VPC anchor → fw_row_0 → fw_row_1 → ...
        _chain: list[str] = []
        if vpc_anchor_addr and vpc_anchor_addr in nodes:
            _chain.append(nodes[vpc_anchor_addr].nodeid)
        _chain.extend(_fw_row_anchors)
        for i in range(len(_chain) - 1):
            dot.edge(_chain[i], _chain[i + 1], style="invis", weight="100")

        # === Visible edges ===
        for edge in edges:
            src = nodes.get(edge.source)
            tgt = nodes.get(edge.target)
            if src and tgt:
                label = edge.label if config.show_edge_labels else ""
                src_sec = resource_section.get(edge.source)
                tgt_sec = resource_section.get(edge.target)
                cross_section = (src_sec is not None and tgt_sec is not None
                                 and src_sec != tgt_sec)
                if cross_section:
                    # Place label near target node to avoid floating text
                    src >> DEdge(color=edge.color, style=edge.style,
                                constraint="false", headlabel=label,
                                labeldistance="2", labelangle="-25") >> tgt
                else:
                    src >> DEdge(label=label, color=edge.color,
                                style=edge.style) >> tgt

    output = f"{config.output_filename}.{config.output_format}"
    log.info(f"Diagram saved to {output}")
    return output


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Generate AWS architecture diagram from Terraform state file"
    )
    parser.add_argument("state_file", help="Path to terraform.tfstate JSON file")
    parser.add_argument("-o", "--output", default="architecture", help="Output filename without extension (default: architecture)")
    parser.add_argument("-f", "--format", default="png", choices=["png", "svg", "pdf", "dot"], help="Output format (default: png)")
    parser.add_argument("-n", "--name", default="", help="Diagram title (default: derived from VPC name)")
    parser.add_argument("-d", "--direction", default="TB", choices=["TB", "BT", "LR", "RL"], help="Layout direction (default: TB)")
    parser.add_argument("--exclude", nargs="*", default=[], help="Resource types to exclude")
    parser.add_argument("--show-iam", action="store_true", help="Show IAM roles (hidden by default)")
    parser.add_argument("--show-monitoring", action="store_true", help="Show CloudWatch alarms and SNS topics")
    parser.add_argument("--show-security", action="store_true", help="Show ACM certs, Secrets Manager, KMS, WAF")
    parser.add_argument("--show-cicd", action="store_true", help="Show CodeDeploy, SQS")
    parser.add_argument("--show-all", action="store_true", help="Show all optional resource categories")
    parser.add_argument("--no-iam", action="store_true", help=argparse.SUPPRESS)  # deprecated
    parser.add_argument("--no-monitoring", action="store_true", help=argparse.SUPPRESS)  # deprecated
    parser.add_argument("--no-edge-labels", action="store_true", help="Hide labels on edges")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    # Handle deprecated flags
    if args.no_iam:
        log.warning("--no-iam is deprecated (IAM is now hidden by default). Use --show-iam to show.")
    if args.no_monitoring:
        log.warning("--no-monitoring is deprecated (monitoring is now hidden by default). Use --show-monitoring to show.")

    config = Config(
        state_file_path=args.state_file,
        output_filename=args.output,
        output_format=args.format,
        direction=args.direction,
        diagram_name=args.name,
        exclude_types=args.exclude or [],
        show_iam=args.show_iam,
        show_monitoring=args.show_monitoring,
        show_security=args.show_security,
        show_cicd=args.show_cicd,
        show_all=args.show_all,
        show_edge_labels=not args.no_edge_labels,
    )

    resources, id_index, arn_index = parse_state(config)
    containment, edge_list = resolve_relationships(resources, id_index, arn_index)
    output_path = build_diagram(config, resources, id_index, arn_index, containment, edge_list)
    print(f"Diagram generated: {output_path}")


if __name__ == "__main__":
    main()

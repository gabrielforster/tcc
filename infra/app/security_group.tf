# No port 22: shells and deploys go through SSM. The description is ForceNew, so it still
# names the LiveKit and TURN ports this group no longer opens.
resource "aws_security_group" "app" {
  name        = "tcc-prod"
  description = "tcc prod: web, LiveKit WebRTC and TURN. No SSH."
  vpc_id      = aws_vpc.main.id

  tags = {
    Name = "tcc-prod"
  }
}

locals {
  ingress_rules = {
    http = {
      description = "HTTP: ACME HTTP-01 challenge and redirect to HTTPS (Caddy)"
      protocol    = "tcp"
      from_port   = 80
      to_port     = 80
    }
    https = {
      description = "HTTPS: app and Grafana (Caddy)"
      protocol    = "tcp"
      from_port   = 443
      to_port     = 443
    }
    https_quic = {
      description = "HTTP/3 (QUIC). Optional: Caddy serves it by default, clients fall back to TCP"
      protocol    = "udp"
      from_port   = 443
      to_port     = 443
    }
  }
}

resource "aws_vpc_security_group_ingress_rule" "public" {
  for_each = local.ingress_rules

  security_group_id = aws_security_group.app.id
  description       = each.value.description
  ip_protocol       = each.value.protocol
  from_port         = each.value.from_port
  to_port           = each.value.to_port
  cidr_ipv4         = "0.0.0.0/0"

  tags = {
    Name = "tcc-prod-${each.key}"
  }
}

# Egress reaches GHCR, Docker Hub, apt, S3 and SSM, none of them on fixed addresses.
#trivy:ignore:AVD-AWS-0104
resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.app.id
  description       = "All outbound"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"

  tags = {
    Name = "tcc-prod-egress"
  }
}

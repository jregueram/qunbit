data "oci_identity_region_subscriptions" "tenancy" {
  tenancy_id = var.tenancy_ocid
}

data "oci_identity_availability_domains" "regional" {
  compartment_id = var.tenancy_ocid
}

data "oci_core_images" "ubuntu_arm" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04"
  shape                    = local.shape
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"

  filter {
    name   = "display_name"
    values = ["^Canonical-Ubuntu-24\\.04-aarch64-"]
    regex  = true
  }
}

locals {
  shape = "VM.Standard.A1.Flex"
  home_regions = [
    for r in data.oci_identity_region_subscriptions.tenancy.region_subscriptions : r.region_name if r.is_home_region
  ]
  domain_names = sort(data.oci_identity_availability_domains.regional.availability_domains[*].name)
  metadata     = merge({ ssh_authorized_keys = trimspace(var.ssh_public_key) }, var.cloud_init == "" ? {} : { user_data = base64encode(var.cloud_init) })
}

resource "oci_core_vcn" "qunbit" {
  compartment_id = var.compartment_ocid
  cidr_blocks    = ["10.73.0.0/16"]
  display_name   = "qunbit-vcn"

  lifecycle {
    precondition {
      condition     = var.always_free_capacity_verified
      error_message = "Comprueba la cuota Always Free libre y confirma la variable antes de planificar el despliegue."
    }
    precondition {
      condition     = contains(local.home_regions, var.region)
      error_message = "Selecciona la región natal de esta tenencia."
    }
  }
}

resource "oci_core_internet_gateway" "public" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.qunbit.id
  display_name   = "qunbit-internet"
  enabled        = true
}

resource "oci_core_route_table" "public" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.qunbit.id
  display_name   = "qunbit-public"

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.public.id
  }
}

resource "oci_core_security_list" "public" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.qunbit.id
  display_name   = "qunbit-web-ssh"

  egress_security_rules {
    protocol    = "all"
    destination = "0.0.0.0/0"
    stateless   = false
  }

  dynamic "ingress_security_rules" {
    for_each = { "22" = var.ssh_ingress_cidr, "80" = "0.0.0.0/0", "443" = "0.0.0.0/0" }
    content {
      protocol  = "6"
      source    = ingress_security_rules.value
      stateless = false
      tcp_options {
        min = tonumber(ingress_security_rules.key)
        max = tonumber(ingress_security_rules.key)
      }
    }
  }

  # ICMP fragmentation needed, para detección de MTU en el trayecto IPv4.
  ingress_security_rules {
    protocol  = "1"
    source    = "0.0.0.0/0"
    stateless = false
    icmp_options {
      type = 3
      code = 4
    }
  }
}

resource "oci_core_subnet" "public" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.qunbit.id
  cidr_block                 = "10.73.1.0/24"
  display_name               = "qunbit-public"
  prohibit_public_ip_on_vnic = false
  route_table_id             = oci_core_route_table.public.id
  security_list_ids          = [oci_core_security_list.public.id]
}

resource "oci_core_instance" "qunbit" {
  compartment_id       = var.compartment_ocid
  availability_domain  = try(local.domain_names[var.availability_domain_number - 1], null)
  display_name         = "qunbit"
  shape                = local.shape
  metadata             = local.metadata
  preserve_boot_volume = false

  shape_config {
    ocpus         = 1
    memory_in_gbs = 6
  }

  source_details {
    source_type             = "image"
    source_id               = try(data.oci_core_images.ubuntu_arm.images[0].id, null)
    boot_volume_size_in_gbs = 50
    boot_volume_vpus_per_gb = 10
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.public.id
    assign_public_ip = true
  }

  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  lifecycle {
    # Mantiene la VM y sus datos cuando Oracle publica una imagen mensual nueva.
    ignore_changes = [source_details[0].source_id]
    precondition {
      condition     = var.availability_domain_number <= length(local.domain_names)
      error_message = "El dominio solicitado no existe en la región seleccionada."
    }
    precondition {
      condition     = length(data.oci_core_images.ubuntu_arm.images) > 0
      error_message = "OCI no ofrece la imagen estándar Ubuntu 24.04 ARM64 para A1 en este compartimento y región."
    }
  }
}

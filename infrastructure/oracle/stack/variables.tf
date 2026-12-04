variable "tenancy_ocid" {
  type        = string
  description = "OCID de la tenencia, suministrado por Resource Manager."
}

variable "compartment_ocid" {
  type        = string
  description = "OCID del compartimento donde se crean la red y la VM."
}

variable "region" {
  type        = string
  description = "Identificador de la región natal, suministrado por Resource Manager."
}

variable "always_free_capacity_verified" {
  type        = bool
  default     = false
  description = "He comprobado el saldo disponible Always Free de A1, almacenamiento y tráfico en esta tenencia."
}

variable "availability_domain_number" {
  type        = number
  default     = 1
  description = "Dominio de disponibilidad dentro de la región natal, empezando en 1."

  validation {
    condition     = var.availability_domain_number >= 1 && floor(var.availability_domain_number) == var.availability_domain_number
    error_message = "El dominio de disponibilidad debe ser un entero positivo."
  }
}

variable "ssh_ingress_cidr" {
  type        = string
  description = "CIDR IPv4 de administración para SSH. Usa tu dirección pública con /32, o el CIDR de tu VPN."

  validation {
    condition = can(cidrnetmask(var.ssh_ingress_cidr)) && try(
      tonumber(split("/", var.ssh_ingress_cidr)[1]) >= 1, false
    )
    error_message = "Indica un CIDR IPv4 concreto para SSH, por ejemplo 203.0.113.42/32."
  }
}

variable "ssh_public_key" {
  type        = string
  description = "Clave pública OpenSSH de administración, en una sola línea."

  validation {
    condition     = can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/]+={0,2}( [^\r\n]+)?$", trimspace(var.ssh_public_key)))
    error_message = "Pega una clave pública OpenSSH Ed25519, RSA o ECDSA en una sola línea."
  }
}

variable "cloud_init" {
  type        = string
  default     = ""
  description = "Cloud-init opcional en texto plano, sin secretos. Resource Manager conserva las variables y el estado."

  validation {
    condition     = length(base64encode(var.cloud_init)) <= 30000
    error_message = "Reduce el cloud-init para que la metadata total del proveedor quepa en 32 KB."
  }
}

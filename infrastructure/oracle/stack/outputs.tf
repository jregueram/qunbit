output "public_ip" {
  description = "IPv4 pública efímera del servidor."
  value       = oci_core_instance.qunbit.public_ip
}

output "instance_id" {
  description = "OCID de la VM para consulta en Compute."
  value       = oci_core_instance.qunbit.id
}

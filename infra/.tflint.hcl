config {
  call_module_type = "none"
}

plugin "terraform" {
  enabled = true
  preset  = "all"
}

# Written for reusable modules; these roots split one file per concern.
rule "terraform_standard_module_structure" {
  enabled = false
}

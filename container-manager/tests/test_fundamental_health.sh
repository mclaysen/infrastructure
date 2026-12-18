#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -f "$tmp/inventory" "$tmp/output" "$tmp/compose.yml" "$tmp/compose.json" "$tmp/stack-root/fundamental_health/compose.yml" "$tmp/container-manager/stacks/fundamental_health.yml.j2" "$tmp/container-manager/playbooks/process-containers.yml" "$tmp/container-manager/playbooks/fundamental-health-test.yml" "$tmp/container-manager/playbooks/setup-test.yml" "$tmp/container-manager/handlers/main.yml" "$tmp/container-manager/tasks/apps.yml" "$tmp/group_vars/portainer_managers/vars.yml" "$tmp/group_vars/portainer_managers/vault.yml"; rmdir "$tmp/stack-root/fundamental_health" 2>/dev/null || true; rmdir "$tmp/stack-root" "$tmp/container-manager/stacks" "$tmp/container-manager/playbooks" "$tmp/container-manager/handlers" "$tmp/container-manager/tasks" "$tmp/container-manager" "$tmp/group_vars/portainer_managers" "$tmp/group_vars" "$tmp"' EXIT

mkdir -p "$tmp/container-manager/playbooks" "$tmp/container-manager/handlers" \
  "$tmp/container-manager/tasks" "$tmp/container-manager/stacks" "$tmp/stack-root" \
  "$tmp/group_vars/portainer_managers"
cp "$root/container-manager/playbooks/process-containers.yml" "$tmp/container-manager/playbooks/"
cp "$root/container-manager/stacks/fundamental_health.yml.j2" "$tmp/container-manager/stacks/"
printf '[]\n' > "$tmp/container-manager/handlers/main.yml"
printf '[]\n' > "$tmp/container-manager/tasks/apps.yml"
printf '{}\n' > "$tmp/group_vars/portainer_managers/vars.yml"
printf '{}\n' > "$tmp/group_vars/portainer_managers/vault.yml"
printf '[container_manager]\nlocalhost ansible_connection=local ansible_become=false\n' > "$tmp/inventory"

digest=$(printf '%064d' 0)
image="ghcr.io/fundamentalhealth/fundamental-health-ui@sha256:$digest"
vars=$(jq -cn --arg image "$image" '{
  fundamental_health_stack_enabled: true,
  fundamental_health_image: $image,
  fundamental_health_port: 5101,
  fundamental_health_contact_form_enabled: true,
  fundamental_health_recaptcha_key: "key\"with\\slashes",
  fundamental_health_site_verification: "",
  fundamental_health_gtm_id: "tag$demo",
  fundamental_health_api_url: "https://example.test",
  container_manager_host_ip: "192.0.2.10"
}')
playbook="$tmp/container-manager/playbooks/process-containers.yml"

ansible-playbook -i "$tmp/inventory" "$playbook" --syntax-check > "$tmp/output" 2>&1 || {
  cat "$tmp/output" >&2; exit 1;
}
# Run the shared setup with only this stack and paths confined to the temporary directory.
awk -v stack_root="$tmp/stack-root" '
  /^    - name: Validate required secrets$/ { exit }
  /^        - \/opt\/compose\// && $0 !~ /\/fundamental_health$/ { next }
  /^        - \{src: / && index($0, "fundamental_health.yml.j2") == 0 { next }
  { gsub("/opt/compose", stack_root); print }
' "$playbook" > "$tmp/container-manager/playbooks/setup-test.yml"
ansible-playbook -i "$tmp/inventory" "$tmp/container-manager/playbooks/setup-test.yml" \
  -e "$(printf '%s' "$vars" | jq -c '.fundamental_health_stack_enabled = false')" \
  > "$tmp/output" 2>&1 || { cat "$tmp/output" >&2; exit 1; }
test -f "$tmp/stack-root/fundamental_health/compose.yml"
docker compose -p fundamental_health -f "$tmp/stack-root/fundamental_health/compose.yml" config --format json > "$tmp/compose.json"
jq -e --arg image "$image" '.services.ui.image == $image' "$tmp/compose.json" > /dev/null

# Isolate the gated tasks so they cannot deploy other stacks during this test.
awk '
  /^  tasks:$/ { print; skip = 1; next }
  /^    - name: Validate the FundaMental Health settings$/ { skip = 0 }
  /^    - name: Deploy cloudflared container$/ { exit }
  !skip { print }
' "$playbook" > "$tmp/container-manager/playbooks/fundamental-health-test.yml"
playbook="$tmp/container-manager/playbooks/fundamental-health-test.yml"
ansible-playbook -i "$tmp/inventory" "$playbook" --check \
  -e "$(printf '%s' "$vars" | jq -c '.fundamental_health_stack_enabled = false')" \
  > "$tmp/output" 2>&1 || { cat "$tmp/output" >&2; exit 1; }
grep -Fq 'skipping: [localhost]' "$tmp/output" || { cat "$tmp/output" >&2; exit 1; }

expect_failure() {
  if ansible-playbook -i "$tmp/inventory" "$playbook" --check \
    -e "$2" > "$tmp/output" 2>&1; then
    echo "Expected $1 to be rejected" >&2
    exit 1
  fi
  if ! grep -Fq "$3" "$tmp/output"; then
    cat "$tmp/output" >&2
    exit 1
  fi
}
expect_failure "mutable image tag" \
  "$(printf '%s' "$vars" | jq -c '.fundamental_health_image = "ghcr.io/fundamentalhealth/fundamental-health-ui:latest"')" \
  "fundamental_health_image"
expect_failure "blank site key with valid digest" \
  "$(printf '%s' "$vars" | jq -c '.fundamental_health_recaptcha_key = " "')" \
  "fundamental_health_recaptcha_key"
sha=$(printf '%040d' 0)
expect_failure "blank site key with valid SHA tag" \
  "$(printf '%s' "$vars" | jq -c --arg sha "$sha" '.fundamental_health_image = ("ghcr.io/fundamentalhealth/fundamental-health-ui:" + $sha) | .fundamental_health_recaptcha_key = " "')" \
  "fundamental_health_recaptcha_key"

ansible -i "$tmp/inventory" localhost -m ansible.builtin.template \
  -a "src=$root/container-manager/stacks/fundamental_health.yml.j2 dest=$tmp/compose.yml mode=0600" \
  -e "$vars" > "$tmp/output" 2>&1 || { cat "$tmp/output" >&2; exit 1; }
docker compose -p fundamental_health -f "$tmp/compose.yml" config --format json > "$tmp/compose.json"
jq -e --arg image "$image" \
  '.services.ui.image == $image and
   .services.ui.ports[0].host_ip == "192.0.2.10" and
   (.services.ui.ports[0].published | tonumber) == 5101 and
   .services.ui.ports[0].target == 3000 and
   .services.ui.environment.REACT_APP_CONTACT_FORM_ENABLED == "true" and
   .services.ui.environment.REACT_APP_RECAPTCHA_KEY == "key\"with\\slashes" and
   (.services.ui.environment.REACT_APP_GTM_ID | gsub("\\$\\$"; "$")) == "tag$demo" and
   (.services.ui | has("build") | not)' "$tmp/compose.json" > /dev/null

ansible -i "$tmp/inventory" localhost -m ansible.builtin.template \
  -a "src=$root/container-manager/stacks/fundamental_health.yml.j2 dest=$tmp/compose.yml mode=0600" \
  -e "$(printf '%s' "$vars" | jq -c '.fundamental_health_contact_form_enabled = false | .fundamental_health_recaptcha_key = ""')" \
  > "$tmp/output" 2>&1 || { cat "$tmp/output" >&2; exit 1; }
docker compose -p fundamental_health -f "$tmp/compose.yml" config --format json > "$tmp/compose.json"
jq -e '.services.ui.environment.REACT_APP_CONTACT_FORM_ENABLED == "false" and
       .services.ui.environment.REACT_APP_RECAPTCHA_KEY == ""' "$tmp/compose.json" > /dev/null

echo "FundaMental Health stack validation passed"

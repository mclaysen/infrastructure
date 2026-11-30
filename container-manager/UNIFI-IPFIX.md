# UniFi IPFIX with GoFlow2 and Loki

This setup sends UniFi gateway flows to GoFlow2, then uses the existing Alloy,
Loki, and Grafana stack:

```text
UniFi gateway --IPFIX/UDP--> GoFlow2 --JSON logs--> Alloy --> Loki --> Grafana
```

The monitoring stack includes the GeoIP database updater, the GoFlow2
collector, a GoFlow2 Prometheus scrape job and health probe, a collector
overview dashboard, a network traffic dashboard, the Sankey panel plugin, and
Loki retention. The UniFi gateway exports unsampled IPFIX flows, and records
reach Loki and the dashboards. Alloy GeoIP enrichment is not yet configured.

## 1. GoFlow2 collector

[monitoring.yml.j2](stacks/monitoring.yml.j2) defines the `goflow2` service on
`monitoring-network`. Its image is pinned by `goflow2_version` in
[vars.yml](../group_vars/portainer_managers/vars.yml). It publishes UDP 2055 on
the container-manager host IP, exposes HTTP port 8080 only to the Docker network,
and has a Docker health check against `/__health`. Its `json-file` logs are
capped at 20 MB x 3 files (compressed), because Alloy streams them to Loki and
the local copy is only a buffer.

GoFlow2 listens for IPFIX on UDP 2055 and prints JSON to stdout by default.
The existing [Alloy configuration](templates/alloy_config.alloy.j2) discovers
Docker containers and forwards their logs to Loki, so no additional log shipper
is needed. UDP 2055 is not yet restricted to the gateway; the host has no
firewall, tracked in the [README](../README.md) TODO.

GoFlow2 also serves `/metrics` and `/__health` on TCP port 8080 by default.
The health endpoint returns 200 after the collector starts and 503 when it is
not collecting; it does not prove that flows are arriving or being decoded.
Docker reports an unhealthy status but does not restart a running container
solely because its health check fails. The Docker health check relies on the
image's `wget`.
See the [GoFlow2 HTTP server implementation](https://github.com/netsampler/goflow2/blob/v2.2.7/pkg/goflow2/httpserver/httpserver.go).

[prometheus_config.yml.j2](stacks/prometheus_config.yml.j2) scrapes
`goflow2:8080/metrics` in the `goflow2` job and probes
`http://goflow2:8080/__health` through the `blackbox_http2xx` job. The
playbook's existing `Recreate Prometheus` handler applies changes to the
Prometheus configuration.

## 2. GoFlow2 overview dashboard

[goflow2_overview.json](grafana_dashboards/goflow2_overview.json) is a
provisioned Grafana dashboard that uses the Prometheus datasource. It shows:

| Panel | PromQL | Meaning |
| --- | --- | --- |
| Metrics scrape | `min(up{job="goflow2"})` | Whether Prometheus can scrape the collector. |
| Collector health | `min(probe_success{job="blackbox_http2xx", instance="http://goflow2:8080/__health"})` | Whether the HTTP health probe succeeds. |
| Active exporters | `count(sum by (remote_ip) (increase(goflow2_flow_traffic_packets_total{job="goflow2", type="netflow"}[$__range])) > 0)` | Exporters that sent packets in the selected range. |
| Packets in range | `sum(increase(goflow2_flow_traffic_packets_total{job="goflow2", type="netflow"}[$__range]))` | Packets received in the selected range. |
| Received packets/s | `sum(rate(goflow2_flow_traffic_packets_total{job="goflow2", type="netflow"}[$__rate_interval]))` | NetFlow/IPFIX export datagrams received. |
| IPFIX data records/s | `sum(rate(goflow2_flow_process_nf_flowset_records_total{job="goflow2", version="10", type="DataFlowSet"}[$__rate_interval]))` | Records in processed IPFIX data sets. |
| Decoder errors/s | `sum(rate(goflow2_flow_decoder_error_total{job="goflow2", name="netflow"}[$__rate_interval]))` and `sum(rate(goflow2_flow_process_nf_errors_total{job="goflow2", error="template_not_found"}[$__rate_interval]))` | Decoding errors, including missing-template errors. |
| Dropped packets/s | `sum(rate(goflow2_flow_dropped_packets_total{job="goflow2"}[$__rate_interval]))` | Drops reported by the GoFlow2 receiver. |

These are collector metrics, not total network traffic. Data-record counts
do not prove that records reached Loki, and receiver drops do not represent
every possible network or kernel drop. Some counters appear only after the
relevant event occurs; a panel with no data is not necessarily zero. Missing
scrape or probe data is shown as unknown, not healthy. Missing-template errors
are expected briefly after GoFlow2 restarts, until the exporter resends
templates.

Deploy the dashboard with [grafana.yml](playbooks/grafana.yml), which
provisions all repository dashboards and removes deployed JSON dashboards
absent from the repository. Validate the panels after GoFlow2 is deployed and
UniFi is exporting flows.

## 3. Network traffic dashboard

[goflow2_traffic.json](grafana_dashboards/goflow2_traffic.json) is a
provisioned dashboard (`/d/goflow2-traffic`) that uses the Loki datasource to
show the traffic itself, rather than collector health. It was adapted from the
[nxtflow overview dashboard](https://github.com/nertwork/nxtflow/blob/main/charts/nxtflow/files/dashboards/nxtflow-overview.json),
which relies on nxtflow's enricher labels (`job="nxtflow"`, `site`, `dir`,
`src_host`, `dst_host`) that this setup does not produce. Its queries instead
derive what they need from the raw GoFlow2 JSON fields at query time:

- **Direction (`dir`):** a record is `down` when `in_if` is the WAN interface,
  `up` when `out_if` is the WAN interface, and `lan` (inter-VLAN) otherwise.
  The WAN interface index is the **WAN interface** dashboard variable. It is
  `4` on this gateway; the LAN VLANs are 32 to 35. Change the variable if the
  index changes.
- **Client and remote host:** the LAN client is the destination of a download
  and the source of anything else, and the remote host is the other address.
  Hosts are shown as IP addresses; there are no names, countries, or ASNs
  until enrichment is added.
- **Service port (`svc_port`):** the lower of the source and destination ports,
  which is usually the service. It can be wrong for inbound connections to a
  high port.
- **Noise:** multicast, broadcast, and link-local destinations are excluded.

Variables are **WAN interface**, **Direction** (down, up, lan), and **Search**
(a line filter such as an IP address or port). Panels include download, upload,
total, and record-count stats, bandwidth over time, protocol mix, traffic by
LAN segment (the /24 of the client), traffic by remote host, top clients, remote
hosts, and service ports, a client-to-remote Sankey, top connections and
conversations, and a collapsed raw-log panel.

Each query uses `sum_over_time` or `rate` over the unwrapped `bytes` field, so
values are bytes converted to bits. Flow records carry the time Alloy ingested
them, not the flow's own start and end, so short-term rates are bursty for
long-lived flows. The dashboard queries were run against Loki with real flows,
but the panel layout has not been reviewed closely.

## 4. Install the Grafana plugin

The Sankey plugin is in the existing setting in
[monitoring.env.j2](stacks/monitoring.env.j2):

```env
GF_PLUGINS_PREINSTALL=grafana-clock-panel,netsage-sankey-panel
```

Grafana downloads the plugin when it starts, and it is installed. The Network
Traffic dashboard uses it for the Sankey panel, which needs a table whose first
and last columns are the source and the value; the panel applies Labels to
fields, Merge, and Organize transformations to produce one.

## 5. Configure Loki retention

The [Loki configuration](templates/loki_config.yml.j2) specifies 90-day
retention. Retention is only enforced when the compactor has
`retention_enabled: true`, so without it logs may remain indefinitely. Flow
logs can be voluminous and contain network activity, so monitor available disk
space.

The configuration enables retention with the filesystem-backed compactor:

```yaml
compactor:
  working_directory: /loki/compactor
  delete_request_store: filesystem
  retention_enabled: true
  compaction_interval: 10m
  retention_delete_delay: 2h
```

It also raises `max_query_length` to `2160h`, because the default (721h) makes
Grafana report "query time range exceeds the limit" for long ranges.

The existing `/loki` volume must remain persistent. Enabling retention affects
all Loki logs, not just flows. A shorter flow-specific policy is set under
`limits_config`:

```yaml
  retention_stream:
    - selector: '{container_name="goflow2"}'
      priority: 1
      period: 168h
```

To ensure Loki picks up a replaced bind-mounted file, the
`Place Loki configuration` task in
[process-containers.yml](playbooks/process-containers.yml) has
`notify: Recreate Loki`, and [main.yml](handlers/main.yml) defines the handler:

```yaml
- name: Recreate Loki
  community.docker.docker_compose_v2:
    project_src: /opt/compose/monitoring
    project_name: monitoring
    services: [loki]
    dependencies: false
    recreate: always
```

Check the Loki logs after deploying for compactor retention messages to confirm
that retention is running.

The Docker daemon is also configured, in
[docker_daemon.json.j2](../shared/templates/docker_daemon.json.j2), to rotate
local container logs (`json-file`, 20 MB x 5, compressed). It applies only to
containers created after Docker restarts, and deploying it restarts Docker and
every container.

See the [Loki retention documentation](https://grafana.com/docs/loki/v3.6.x/operations/storage/retention/)
for details.

## Alloy configuration

Alloy is already deployed and ships all Docker container logs to Loki, so
GoFlow2 needs no Alloy changes to be collected. Alloy changes are needed only
for enrichment such as GeoIP, which is not configured yet.

How Alloy is managed:

- [alloy_config.alloy.j2](templates/alloy_config.alloy.j2) is the only source of
  truth. The `Place Alloy configuration` task in
  [process-containers.yml](playbooks/process-containers.yml) renders it to
  `{{ alloy_config_dir }}/config.alloy` on the host, and the Alloy service in
  [monitoring.yml.j2](stacks/monitoring.yml.j2) bind-mounts that file read-only.
  Never edit the file on the host.
- The task notifies the `Recreate Alloy` handler, like the existing
  `Recreate Prometheus`, so a changed config recreates Alloy. The handler in
  [main.yml](handlers/main.yml) is:

  ```yaml
  - name: Recreate Alloy
    community.docker.docker_compose_v2:
      project_src: /opt/compose/monitoring
      project_name: monitoring
      services: [alloy]
      dependencies: false
      recreate: always
  ```

  Recreating rather than reloading avoids a stale bind mount if the file is
  replaced. Changes to the Alloy service in the Compose template, such as a new
  volume, already recreate Alloy during the normal deploy.
- Alloy also serves its UI on port 12345, which is useful for seeing whether
  the pipeline loaded and whether each component is healthy.

To enrich GoFlow2 flows with GeoIP (not yet implemented or tested):

1. **Mount the databases.** Add the `geoip_data` volume to the Alloy service,
   read-only, for example `geoip_data:/usr/share/GeoIP:ro`. Confirm both
   `.mmdb` files exist first (see [GeoIP database updates](#geoip-database-updates));
   a missing database can prevent the stage, and possibly Alloy, from starting.
2. **Add stages to the existing pipeline.** Put the enrichment inside
   `loki.process "docker_logs"` in the Alloy template, in a `stage.match` with
   the selector `{container_name="goflow2"}`, so other containers' logs are not
   touched. Do not create a second reader for the same logs, which would
   duplicate them. Inside the match, in order:
   1. `stage.json` to extract `src_addr` and `dst_addr`.
   2. `stage.geoip` for the source address, with `db_type = "city"`, then again
      with `db_type = "asn"`.
   3. Copy the results to source-specific names with `stage.template`.
   4. Repeat the lookups for the destination address, and copy those to
      destination-specific names.
   5. `stage.structured_metadata` to attach the copied fields. Do not use
      `stage.labels`: country, city, and ASN values would create too many
      label combinations.

   `stage.geoip` always writes fixed names such as `geoip_country_name` and
   `geoip_city_name` into the shared extracted data, so a second lookup
   overwrites the first, and a lookup with no match can leave the previous
   address's values. That is why the source results must be copied out before
   the destination lookup.
3. **Apply and verify.** Deploy, then check the Alloy UI and Loki:

   ```logql
   {container_name="goflow2"} | json
   ```

   Look for the new fields as structured metadata. Test public and private
   addresses in both directions. Private addresses normally have no match, and
   public locations are approximate, especially for VPNs and CDNs.

See the [Alloy GeoIP stage documentation](https://grafana.com/docs/alloy/v1.14/reference/components/loki/loki.process/#stagegeoip)
for stage arguments and the fields each database type produces.

## GeoIP database updates

This part is deployed and works independently of Alloy and GoFlow2.

The `geoipupdate` service in [monitoring.yml.j2](stacks/monitoring.yml.j2)
downloads the GeoLite2 City and ASN databases into the persistent
`monitoring_stack_geoip_data` Docker volume and checks for updates every 72
hours. The City database also provides country information.

- **Credentials:** `max_mind_account_id` and `max_mind_license_key` come from
  the container-manager Ansible Vault and are rendered into a separate raw
  environment file (`geoipupdate.env`, root-owned, mode `0600`). The VPS has its
  own copy in its Vault, so update both when rotating shared MaxMind
  credentials.
- **Settings:** editions, frequency, and verbosity are in
  [monitoring.env.j2](stacks/monitoring.env.j2); the image version is
  `max_mind_geoipupdate_version` in
  [vars.yml](../group_vars/portainer_managers/vars.yml).
- **Verify:** after deploying, check the `geoipupdate` logs and confirm that
  `GeoLite2-City.mmdb` and `GeoLite2-ASN.mmdb` exist in the volume. Updates
  after that are silent unless they fail, so check the logs and container
  health occasionally.
- **Updates and Alloy:** the updater replaces database files but does not tell
  Alloy. Once Alloy reads the databases, assume it loads them at startup
  (verify this) and that new data needs an Alloy restart. A scheduled restart
  or a restart after a successful update still needs to be designed and tested.
- **License:** GeoLite's license requires deleting old databases within 30 days
  of a new release; the updater's regular replacement satisfies this as long
  as it keeps running. See
  [MaxMind's update documentation](https://dev.maxmind.com/geoip/updating-databases/).

## Other enrichment to consider

These are ideas for making flows easier to understand; they are not configured
(except for the query-time direction noted below):

- **Device names:** Map local IPs to UniFi client names for diagrams such as
  `Laptop -> Cloudflare`. This requires a client inventory or cached lookup.
  IPs can be reassigned, so preserve the original IP and the name observed
  when the flow was processed.
- **Network grouping:** Map local subnets to names such as trusted, IoT, or
  guest. A subnet mapping is not necessarily the actual VLAN; NAT and routing
  can obscure the original network.
- **Direction:** The Network Traffic dashboard already derives direction from
  the WAN interface at query time. Storing it with each flow would be based on
  known local IPv4 and IPv6 ranges, and VPNs and NAT can make that ambiguous.
- **Protocol and port:** Use these fields for filtering when the exporter
  provides them. A port does not reliably identify an application.

Start with device names and network grouping. Keep enriched values as
structured metadata rather than Loki stream labels, and retain the original
flow fields.

## 6. Deploy and enable IPFIX

Review the changes, then deploy using the existing Ansible workflow:

```bash
ansible-playbook container-manager/playbooks/process-containers.yml \
  --limit container-VM --vault-password-file ./.vault_pass \
  -e immich_stack_enabled=true
```

The playbook reconciles multiple stacks. As described in the
[main README](../README.md), omit the Immich variable only if its deployment
should be skipped.

In UniFi Network, open **Settings > CyberSecure > Traffic Logging** and enable
**NetFlow (IPFIX)**. Set the collector to the container-manager host IP
(`192.168.86.202`) and UDP port 2055, and choose IPFIX as the version (NetFlow
v9 also works; avoid v5, which lacks IPv6). Turn sampling off or use the lowest
rate: hash sampling at 512 keeps about 1 in 512 flows and would hide most
traffic. Flow volume on this network is a few hundred records per minute, so
sampling is unnecessary. With sampling off, records show `sampling_rate` 0. Ubiquiti documents version and storage requirements; in
particular, the UDM Pro needs installed storage for full traffic logging.
See [Ubiquiti's traffic logging documentation](https://help.ui.com/hc/en-us/articles/32201256219799-Traffic-Flows-and-Traffic-Logging-in-UniFi-Network).

## 7. Query and visualize flows

In Grafana Explore, select Loki and check for decoded records:

```logql
{container_name="goflow2"} | json
```

IPFIX templates may take a few minutes to arrive. If no records appear, check
the gateway destination, UDP firewall rules, and GoFlow2 logs.

In Grafana Explore, select Prometheus and verify that the metrics scrape and
health probe succeed:

```promql
up{job="goflow2"}
```

```promql
probe_success{job="blackbox_http2xx", instance="http://goflow2:8080/__health"}
```

Both should return `1`. Check the container's Docker health status as well;
neither an HTTP health check nor a successful scrape confirms that IPFIX
packets or decoded flows are arriving.

The Network Traffic dashboard already includes a Sankey panel. To build your own
Sankey, use Loki and an **instant** query:

```logql
topk(20,
  sum by (src_addr, dst_addr) (
    sum_over_time(
      {container_name="goflow2"}
      | json src_addr="src_addr", dst_addr="dst_addr", flow_bytes="bytes"
      | unwrap flow_bytes
      | __error__="" [$__range]
    )
  )
)
```

This sums reported bytes for the top 20 source/destination pairs in the
selected time range. Use Grafana's **Labels to fields** and **Organize fields**
transformations to produce one table ordered `src_addr`, `dst_addr`, `Value`.
Check the result in table view, then select the Sankey visualization.

Keep IP addresses and ports in JSON, not Loki stream labels, to avoid excessive
label cardinality. Queries over many IP pairs can still be expensive; start
with a short time range. With sampling off, the byte totals are the reported
traffic. If sampling is enabled, the queries do not scale for it, so totals
would be too low.

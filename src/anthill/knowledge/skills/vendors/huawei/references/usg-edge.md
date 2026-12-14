---
skill_id: vendor.huawei.usg-edge.ref
version: 1.0.0
kind: vendor
summary: USG6000E routed edge examples for Easy-IP, policy deployment and HA roles.
applicability:
  vendor: huawei
  os_family: huawei-vrp-ctbench
  os_versions:
    - V600R007C20SPC500
---

# USG6000E routed edge

These examples use USG6000E-E03/E07 at V600R007C20SPC500. The linked
tables cover additional models and later releases in these designs. The
section declares only the common baseline. Product, deployment and patch
still need confirmation.

## Single routed edge

Huawei Qiankun [single-firewall scope](https://support.huaweicloud.com/qiankunbpr-qiankuncs/qiankuncs_tce_ess_0076.html)
and [configuration guide, steps 2–5 and deployment check](https://support.huaweicloud.com/qiankunbpr-qiankuncs/qiankuncs_tce_ess_0078.html)
associate routed inside and public interfaces with zones. Easy-IP source NAT
uses the public interface address. The configured source range, selected
uplink and effective route determine whether that address is expected.
A gateway may already supply reachability without a manually defined
default route. Compare an actual mapping and egress tuple to the public
address in use at the time.

In this onboarding scenario automatic security policy delivery is conditional
on the existing policy set. Additional custom rules can prevent automatic
delivery. A cloud package and the active local rule list are independent
observations. The linked [policy FAQ, steps 1.6 and 2](https://support.huaweicloud.com/qiankunbpr-qiankuncs/qiankuncs_devicetoyun_ess_7002.html)
distinguishes locally sourced traffic from interzone traffic. A permit can
reference antivirus and intrusion prevention profiles. Profile activation
requires a commit in this example. An inspection verdict needs a correlated
event beyond the rule's action.

## Routed pair

The [HA design and constraints](https://support.huaweicloud.com/qiankunbpr-qiankuncs/qiankuncs_tce_ess_0062.html)
use active/standby links, upstream OSPF and downstream VRRP.
[Configuration, steps 1–4](https://support.huaweicloud.com/qiankunbpr-qiankuncs/qiankuncs_tce_ess_0064.html)
separates the heartbeat interface from production routing and describes
automatic synchronization of policies created after pairing. The guide
distinguishes onboarding steps around V600R007C20SPC602. It supplies no
universal steady-state default action.

In [verification, steps 1–2](https://support.huaweicloud.com/qiankunbpr-qiankuncs/qiankuncs_tce_ess_0067.html)
the HA panel reports current operating mode and role on both peers.
Upstream routing is a distinct view. These views leave peer session
installation, downstream ownership and bidirectional traffic unverified.
Knowledge gaps include exact HRP replication coverage and processing order
for combined destination and source translation.

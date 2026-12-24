---
skill_id: diagnostic.acl
version: 1.0.0
kind: diagnostic
summary: ACL entry order, attachment, consumer actions and counter scope.
aliases:
  - ACL
  - access control list
  - ACE
  - 访问控制列表
  - 访问控制
topics:
  - packet filter
  - wildcard
  - rule order
  - classifier
  - hit count
  - 流分类
  - 匹配顺序
references: []
---

# Access Control Lists

## Rules and consumers

An ACL names entries with predicates and actions. An attachment defines
which traffic can reach that list. Resolve the address family, interface or
feature, direction and instance. Interpret addresses with their declared
mask convention. For a wildcard where a one means ignore, only zero-bit
positions constrain equality. Huawei's [S-series wildcard example](https://info.support.huawei.com/network/ptmngsys/Web/tsrev_s/cn/content/s/31_MQC_Configuration_Does_Not_Take_Effect/edesk_MQC_Configuration_Does_Not_Take_Effect_edesk004.html)
illustrates a /24 with a final wildcard octet of 255. The example does not
specify a build or establish support for other masks.
A port predicate depends on the relevant transport header being available.

In the ordered model in RFC 8519 the first matching entry decides. Overlap
matters when earlier conditions include the observed packet and change its
treatment. Effective evaluation order may differ from textual order.
Explicit deny, no match and an unattached list are distinct outcomes.
Filtering, selection for encryption and classification for a traffic
behavior each have a consumer-specific contract. A permit in a selector
cannot independently establish delivery.

## Observations and counterexamples

- A correct entry in an unused list cannot classify the target. An effective
  binding at the observed ingress, compiled policy status and a corresponding
  rule decision distinguish attachment errors from an address or protocol
  mismatch. A resource installation failure can leave configuration visible
  without an operational rule. Its location and policy identity matter.
- Entry packet and octet deltas may be per attachment or aggregated. A
  shared list can grow at another interface. A zero needs known counter
  support, enabled statistics, a stable reset epoch and actual candidate
  arrivals before it bears on a miss. A later drop needs its own evidence.
- An independent downstream observation of the same packet challenges a
  proposed local discard. CPU-bound counters describe a different path
  from transit traffic. `diagnostic.observation_planes` covers this distinction.

## Scope and sources

[RFC 8519 §§1, 3, 4.1](https://www.rfc-editor.org/rfc/rfc8519.html)
defines the ACL data model and optional counter scopes. Huawei AR examples
are included in the `vendor.huawei` guidance. In the [USG6600 V100R001C30SPC300
VPN guide, steps 3, 7 and 8](https://support.huaweicloud.com/admin-vpn/vpn_admin_0015.html)
a VPN-instance ACL selects traffic for an IPsec policy on a subinterface.
Its permit does not prove tunnel establishment.

As a separate measurement example, Huawei Cloud CFW's [CLI reference,
access control rules](https://support.huaweicloud.com/intl/zh-cn/clir-cfw/CFW-cli.html)
and [API v1, response table](https://support.huaweicloud.com/intl/zh-cn/api-cfw/ListAclRuleHitCount.html)
define `ListAclRuleHitCount` results by rule ID and trigger count. These are
cloud statistics with no implied VRP packet count. Knowledge gaps include
unmatched actions, automatic sorting and counter availability for other
consumers and releases.

On Huawei LSW V200, [ALM-3276800074, parameters and handling](https://support.huaweicloud.com/moredocuments-qiankuncs/alarm_detail_278561517_3276800074.html)
associates reason 72 with an installation failure. Slot resource occupancy
alone cannot identify the affected flow.

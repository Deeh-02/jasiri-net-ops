# NETWORK HEALTH: speed-log (CCR2116, 03:30 and 20:30). Downloads 250 MB from
# the Frankfurt server in one stream and logs one SPEED line with the uplink's
# download load just before it.
#
# FOLLOWS THE UPLINK (2026-12-03): the load is read on the port the ACTIVE
# default route leaves by, not a fixed sfp-sfpplus1.
#
# The SPEED line's format is fixed by the Frankfurt shipper: don't change it.
# Install: Winbox -> System -> Scripts -> speed-log -> Source (paste) -> OK.
:local rx 0
:local upPort ""
:local ar [/ip route find where dst-address=0.0.0.0/0 && routing-table=main && active]
:if ([:len $ar] > 0) do={
  :local ig [:tostr [/ip route get ($ar->0) immediate-gw]]
  :local pc [:find $ig "%"]
  :if ([:typeof $pc] = "num") do={ :set upPort [:pick $ig ($pc + 1) [:len $ig]] }
  :local vl [/interface vlan find where name=$upPort]
  :if ([:len $vl] > 0) do={ :set upPort [/interface vlan get ($vl->0) interface] }
}
:if ([:len $upPort] > 0) do={
  /interface monitor-traffic $upPort once do={:set rx ($"rx-bits-per-second"/1000000)}
}
:do {
  :local r [/tool fetch url="http://195.238.122.164/250MB.bin" keep-result=no as-value]
  :log info ("SPEED single_stream status=" . ($r->"status") . " duration=" . ($r->"duration") . " load_before_mbps=" . $rx)
} on-error={:log warning "SPEED single_stream FAILED"}

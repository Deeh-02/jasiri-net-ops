# NETWORK HEALTH: probe-log (CCR2116, every minute). Logs one PROBE line to the
# Frankfurt server: uplink load, PPPoE count, CPU, connections, and every
# netwatch probe whose comment starts with "p-".
#
# FOLLOWS THE UPLINK (2026-12-03): the uplink is the port the ACTIVE default
# route leaves by (a VLAN followed to the port it rides on), and p-gw pings
# that route's gateway (re-pointed here, as hop-log re-points h-cust). A new
# provider needs no edit here. Before, this read sfp-sfpplus1 and p-gw pinged
# Airtel's 102.0.27.189 by hand.
#
# The PROBE line's format is fixed by the Frankfurt shipper: don't change it.
# Install: Winbox -> System -> Scripts -> probe-log -> Source (paste) -> OK.
:local rx 0; :local tx 0
:local upPort ""; :local upGw ""
:local ar [/ip route find where dst-address=0.0.0.0/0 && routing-table=main && active]
:if ([:len $ar] > 0) do={
  :local ig [:tostr [/ip route get ($ar->0) immediate-gw]]
  :local pc [:find $ig "%"]
  :if ([:typeof $pc] = "num") do={ :set upGw [:pick $ig 0 $pc]; :set upPort [:pick $ig ($pc + 1) [:len $ig]] }
  :local vl [/interface vlan find where name=$upPort]
  :if ([:len $vl] > 0) do={ :set upPort [/interface vlan get ($vl->0) interface] }
}
:if ([:len $upPort] > 0) do={
  /interface monitor-traffic $upPort once do={:set rx ($"rx-bits-per-second"/1000000); :set tx ($"tx-bits-per-second"/1000000)}
}
:if ([:len $upGw] > 0) do={
  :foreach n in=[/tool netwatch find where comment="p-gw"] do={
    :if ([:tostr [/tool netwatch get $n host]] != $upGw) do={ /tool netwatch set $n host=$upGw }
  }
}
:local ppp [/ppp active print count-only]
:local cpu [/system resource get cpu-load]
:local ct [/ip firewall connection tracking get total-entries]
:local line ("PROBE down_mbps=" . $rx . " up_mbps=" . $tx . " ppp=" . $ppp . " cpu=" . $cpu . " conns=" . $ct)
:foreach n in=[/tool netwatch find where comment~"^p-"] do={
  :local c [/tool netwatch get $n comment]
  :set line ($line . " " . $c . "_rtt=" . [/tool netwatch get $n rtt-avg] . " " . $c . "_jit=" . [/tool netwatch get $n rtt-jitter] . " " . $c . "_loss=" . [/tool netwatch get $n loss-percent])
}
:log info $line

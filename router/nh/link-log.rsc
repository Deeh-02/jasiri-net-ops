# NETWORK HEALTH: link-log (CCR2116, every 5 minutes). Logs one LINK line to
# the Frankfurt server: the uplink SFP's power and temperature, and its
# link-down, FCS, error, overflow and drop counters.
#
# FOLLOWS THE UPLINK (2026-12-03): measures the port the ACTIVE default route
# leaves by (a VLAN followed to the port it rides on), not a fixed
# sfp-sfpplus1. OPS knows when that port changes and doesn't compare the new
# port's counters with the old port's. An uplink that isn't an ethernet/SFP
# port (e.g. PPPoE) logs nothing rather than wrong numbers.
#
# The LINK line's format is fixed by the Frankfurt shipper: don't change it.
# Install: Winbox -> System -> Scripts -> link-log -> Source (paste) -> OK.
:local rxp ""; :local txp ""; :local tmp ""
:local upPort ""
:local ar [/ip route find where dst-address=0.0.0.0/0 && routing-table=main && active]
:if ([:len $ar] > 0) do={
  :local ig [:tostr [/ip route get ($ar->0) immediate-gw]]
  :local pc [:find $ig "%"]
  :if ([:typeof $pc] = "num") do={ :set upPort [:pick $ig ($pc + 1) [:len $ig]] }
  :local vl [/interface vlan find where name=$upPort]
  :if ([:len $vl] > 0) do={ :set upPort [/interface vlan get ($vl->0) interface] }
}
:local i [/interface find name=$upPort]
:local e [/interface ethernet find name=$upPort]
:if ([:len $upPort] > 0 && [:len $i] > 0 && [:len $e] > 0) do={
  /interface ethernet monitor $upPort once do={:set rxp $"sfp-rx-power"; :set txp $"sfp-tx-power"; :set tmp $"sfp-temperature"}
  :log info ("LINK rx_dbm=" . $rxp . " tx_dbm=" . $txp . " temp=" . $tmp . " link_downs=" . [/interface get $i link-downs] . " rx_fcs=" . [/interface ethernet get $e rx-fcs-error] . " rx_err_events=" . [/interface ethernet get $e rx-error-events] . " rx_overflow=" . [/interface ethernet get $e rx-overflow] . " tx_drop=" . [/interface ethernet get $e tx-drop-packet])
}

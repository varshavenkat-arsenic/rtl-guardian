# rtl_guardian_vivado.tcl
# Setup in Vivado: Tools -> Custom Commands -> Customize Commands -> (+) Add Command
# Set "Source Tcl file" to this file and check "Add to the toolbar".

set api_url "[https://rtl-guardian-production.up.railway.app](https://rtl-guardian-production.up.railway.app)"
if {[info exists ::env(RTL_GUARDIAN_API)] && $::env(RTL_GUARDIAN_API) ne ""} {
    set api_url $::env(RTL_GUARDIAN_API)
}

set script_dir [file dirname [file normalize [info script]]]
set bridge_py  [file join $script_dir "vivado_client.py"]

set rtl_files [get_files -quiet -of_objects [get_filesets sources_1] -filter {FILE_TYPE == Verilog || FILE_TYPE == SystemVerilog}]
set tb_files  [get_files -quiet -of_objects [get_filesets sim_1]     -filter {FILE_TYPE == Verilog || FILE_TYPE == SystemVerilog}]

if {[llength $rtl_files] == 0} {
    puts "RTL Guardian: No Verilog/SystemVerilog source found in sources_1."
    return
}

set rtl_file [lindex $rtl_files 0]
set tb_file  ""
if {[llength $tb_files] > 0} {
    set tb_file [lindex $tb_files 0]
}

puts "===================================================="
puts "RTL Guardian: Verifying [file tail $rtl_file]"
puts "API Endpoint: $api_url"
puts "===================================================="

set cmd [list python $bridge_py --rtl $rtl_file --api $api_url --mode auto_pilot]
if {$tb_file ne ""} {
    lappend cmd --tb $tb_file
}

if {[catch {set output [exec {*}$cmd 2>@1]} err]} {
    puts $err
} else {
    puts $output
    update_compile_order -fileset sources_1
}

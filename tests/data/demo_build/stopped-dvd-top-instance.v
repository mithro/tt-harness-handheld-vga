// Cut from the generated arty_demo.v (scripts/demo_build_fragments.py).
assign slot_pin_uio_in = 1'd0;
assign project_clk = 1'd0;

tt_um_tinytapeout_dvd_screensaver project(
	// Inputs.
	.clk     (project_clk),
	.ena     (slot_pin_ena),
	.rst_n   (slot_pin_rst_n),
	.ui_in   (slot_pin_ui_in),
	.uio_in  (slot_pin_uio_in),

	// Outputs.
	.uio_oe  (slot_uio_oe),
	.uio_out (slot_uio_out),
	.uo_out  (slot_uo_out)
);

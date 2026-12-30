`timescale 1ns/1ps

module tb_motor_monitor;
    reg        clk;
    reg        rst_n;
    reg        clear_fault;
    reg  [7:0] current_adc;
    reg  [7:0] temp_adc;
    wire       motor_enable;
    wire       fault_trip;
    wire [1:0] fault_code;

    integer errors;

    motor_monitor dut (
        .clk(clk),
        .rst_n(rst_n),
        .clear_fault(clear_fault),
        .current_adc(current_adc),
        .temp_adc(temp_adc),
        .motor_enable(motor_enable),
        .fault_trip(fault_trip),
        .fault_code(fault_code)
    );

    initial clk = 1'b0;
    always #5 clk = ~clk; // 10 ns clock period

    task check;
        input [255:0] label;
        input         exp_en;
        input         exp_trip;
        input [1:0]   exp_code;
        begin
            #1;
            if (motor_enable !== exp_en || fault_trip !== exp_trip || fault_code !== exp_code) begin
                $display("FAIL @%0t ns [%0s]: got en=%b trip=%b code=%b | expected en=%b trip=%b code=%b (I=%0d T=%0d clr=%b)",
                         $time, label, motor_enable, fault_trip, fault_code,
                         exp_en, exp_trip, exp_code, current_adc, temp_adc, clear_fault);
                errors = errors + 1;
            end else begin
                $display("PASS @%0t ns [%0s]: en=%b trip=%b code=%b",
                         $time, label, motor_enable, fault_trip, fault_code);
            end
        end
    endtask

    initial begin
        $dumpfile("wave.vcd");
        $dumpvars(0, tb_motor_monitor);

        errors      = 0;
        rst_n       = 1'b0;
        clear_fault = 1'b0;
        current_adc = 8'd100;
        temp_adc    = 8'd50;

        // 1. Reset & normal run
        repeat (2) @(posedge clk);
        @(negedge clk) rst_n = 1'b1;
        @(posedge clk);
        check("NORMAL_RUN", 1'b1, 1'b0, 2'b00);

        // 2. Exact over-current boundary (180 == CURR_LIMIT) must trip
        @(negedge clk) current_adc = 8'd180;
        @(posedge clk);
        check("EXACT_OC_TRIP", 1'b0, 1'b1, 2'b01);

        // 3. Severe spike (210) followed by drop back to 90 without clear_fault -> must STAY latched
        @(negedge clk) current_adc = 8'd210;
        @(posedge clk);
        @(negedge clk) current_adc = 8'd90;
        repeat (2) @(posedge clk);
        check("LATCH_HOLD_NO_CLEAR", 1'b0, 1'b1, 2'b01);

        // 4. Operator manual clear while readings are safe -> motor re-enables
        @(negedge clk) clear_fault = 1'b1;
        @(posedge clk);
        check("SAFE_MANUAL_CLEAR", 1'b1, 1'b0, 2'b00);
        @(negedge clk) clear_fault = 1'b0;

        // 5. Exact thermal boundary (95 == TEMP_LIMIT) must trip & ignore clear while hot
        @(negedge clk) temp_adc = 8'd95;
        @(posedge clk);
        check("EXACT_OT_TRIP", 1'b0, 1'b1, 2'b10);

        @(negedge clk) clear_fault = 1'b1;
        @(posedge clk);
        check("BLOCK_CLEAR_WHILE_HOT", 1'b0, 1'b1, 2'b10);

        // End simulation
        #10;
        if (errors == 0)
            $display("ALL TESTS PASSED");
        else
            $display("SIMULATION FAILED with %0d error(s)", errors);
        $finish;
    end
endmodule

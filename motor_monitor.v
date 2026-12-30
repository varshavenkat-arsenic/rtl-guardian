module motor_monitor #(
    parameter [7:0] CURR_LIMIT = 8'd180,  // 18.0 A scaled x10
    parameter [7:0] TEMP_LIMIT = 8'd95    // 95 deg C
)(
    input  wire       clk,
    input  wire       rst_n,
    input  wire       clear_fault,
    input  wire [7:0] current_adc,
    input  wire [7:0] temp_adc,
    output reg        motor_enable,
    output reg        fault_trip,
    output reg  [1:0] fault_code          // 2'b00=OK, 2'b01=OC, 2'b10=OT, 2'b11=BOTH
);

    localparam NORMAL        = 1'b0;
    localparam FAULT_LATCHED = 1'b1;

    reg state;

    // INTENTIONAL BUG 1: Strict '>' misses exact threshold limits (180 and 95)
    wire over_curr = (current_adc > CURR_LIMIT);
    wire over_temp = (temp_adc > TEMP_LIMIT);
    wire any_fault = over_curr | over_temp;

    always @(posedge clk) begin
        if (!rst_n) begin
            state        <= NORMAL;
            motor_enable <= 1'b1;
            fault_trip   <= 1'b0;
            fault_code   <= 2'b00;
        end else begin
            case (state)
                NORMAL: begin
                    if (any_fault) begin
                        state        <= FAULT_LATCHED;
                        motor_enable <= 1'b0;
                        fault_trip   <= 1'b1;
                        fault_code   <= {over_temp, over_curr};
                    end else begin
                        motor_enable <= 1'b1;
                        fault_trip   <= 1'b0;
                        fault_code   <= 2'b00;
                    end
                end

                FAULT_LATCHED: begin
                    // INTENTIONAL BUG 2: Auto-restarts without operator clear_fault!
                    if (!any_fault) begin
                        state        <= NORMAL;
                        motor_enable <= 1'b1;
                        fault_trip   <= 1'b0;
                        fault_code   <= 2'b00;
                    end else begin
                        motor_enable <= 1'b0;
                        fault_trip   <= 1'b1;
                        fault_code   <= fault_code | {over_temp, over_curr};
                    end
                end
            endcase
        end
    end

endmodule

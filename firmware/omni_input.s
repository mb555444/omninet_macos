; omni.net M2 RAM-resident mouse/keyboard input + dirty-frame hook.
;
; Loaded into a permanent SysZone block (allocated via _NewPtrSys) from free
; sectors 780-781 of the host virtual floppy overlay. ZERO flash writes needed.
;
; Protocol over DTE UART:
;   TX status: 0xFFFFF07C (nonzero ready), TX data: 0xFFFFF032
;   RX status: 0xFFFFF073 (bit 0 ready),   RX data: 0xFFFFF050
;   Watchdog:  0xFFFFF0BA (write word 1 periodically)
;
; On each _GetNextEvent / _EventAvail / _Button call (with re-entrancy guard):
;   1. Hash framebuffer 0x1A700..0x1FC80 (5472 longwords, 32-bit ROL+XOR).
;      If changed (or force_redraw != 0), transmit RLE-compressed M2FC..FC2M.
;   2. Send "M2IN" (4 bytes). Wait for "M2IR" + count (1 byte).
;   3. Read count 6-byte event records:
;        'M' btn x_hi x_lo y_hi y_lo   absolute mouse + button (0x00=dn, 0x80=up)
;        'K' keycode ascii 0 0 0       key down
;        'k' keycode ascii 0 0 0       key up
;        'F' 0 0 0 0 0                 force full framebuffer resend
;        'R' 0 0 0 0 0                 clean reboot to flash 0x00200008
;   4. If cursor moved, set CrsrNew=0xFF and call JCrsrTask (0x08EE).
;      (Dirty-frame hash check runs after JCrsrTask on the next pass, or
;       immediately if input moved the cursor so cursor updates show at once!)

.text
.globl _start

_start:
    bra.w install

; --- Persistent state (PC-relative inside SysZone block) ---
last_hash:      .long 0xDEADBEEF
orig_gne:       .long 0
orig_ea:        .long 0
orig_btn:       .long 0
force_redraw:   .byte 1
in_hook:        .byte 0
btn_poll_div:   .byte 0
cursor_dirty:   .byte 0
event_buf:      .space 6
.align 2

; ===================================================================
; install(): called once from end of System.data (after trap patches)
; ===================================================================
install:
    movem.l %d0-%d7/%a0-%a6, -(%sp)

    ; Resolve and save original _GetNextEvent ($0170)
    move.w (0x0400 + 0x170 * 2).w, %d0
    bsr.w resolve_trap
    lea orig_gne(%pc), %a1
    move.l %a0, (%a1)

    ; Patch System 1.1's GetNextEvent wrapper (0x1eec) JSR 0x0026f762 -> our
    ; tbox_bypass_gne so shim_event_hook does NOT spam redundant M2FC frames.
    cmpi.w #0x4eb9, 0x60(%a0)
    bne.b 1f
    cmpi.l #0x0026f762, 0x62(%a0)
    bne.b 1f
    lea tbox_bypass_gne(%pc), %a1
    move.l %a1, 0x62(%a0)
1:
    ; Install hook_gne on _GetNextEvent ($0170)
    lea hook_gne(%pc), %a0
    move.w #(0x0400 + 0x170 * 2), %a2
    bsr.w set_ram_trap

    ; Install hook_ea on _EventAvail ($0171)
    lea hook_ea(%pc), %a0
    move.w #(0x0400 + 0x171 * 2), %a2
    bsr.w set_ram_trap

    ; Install hook_btn on _Button ($0174)
    lea hook_btn(%pc), %a0
    move.w #(0x0400 + 0x174 * 2), %a2
    bsr.w set_ram_trap

    ; Initialize cursor/button state cleanly
    move.b #0x80, 0x0172.w          ; MBState = up
    clr.w 0x0a24.w                  ; MenuFlash = 0 (avoid VBL Ticks spin-wait!)
    lea force_redraw(%pc), %a0
    move.b #1, (%a0)                ; force initial frame

    movem.l (%sp)+, %d0-%d7/%a0-%a6
    rts

; D0.W = packed trap table word -> A0 = resolved address
resolve_trap:
    moveq #0, %d1
    move.w %d0, %d1
    add.w %d1, %d1                  ; carry = bit 15 (RAM flag)
    bcs.b 1f
    add.l 0x02ae.w, %d1             ; ROMBase
    move.l %d1, %a0
    rts
1:
    add.l 0x02b2.w, %d1             ; RAMBase
    move.l %d1, %a0
    rts

; A0 = handler in RAM (within 64 KiB of RAMBase), A2 = trap table slot addr
set_ram_trap:
    move.l %a0, %d1
    sub.l 0x02b2.w, %d1             ; offset from RAMBase
    lsr.l #1, %d1
    ori.w #0x8000, %d1              ; RAM flag
    move.w %d1, (%a2)
    rts

; ===================================================================
; Trap wrappers
; ===================================================================

; _GetNextEvent ($A970)
hook_gne:
    bsr.w poll_and_sync
    move.l orig_gne(%pc), -(%sp)
    rts

; Replacement target for System 1.1 wrapper's JSR 0x0026f762.
; Enters TBOX_GET_EVENT+8 (0x26f76c) directly, bypassing flash shim_event_hook.
tbox_bypass_gne:
    moveq #0, %d0
    link.w %a6, #0
    movem.l %d3/%a3, -(%sp)
    jmp 0x0026f76c

; _EventAvail ($A971)
hook_ea:
    bsr.w poll_and_sync
    moveq #-1, %d0
    link.w %a6, #0
    movem.l %d3/%a3, -(%sp)
    jmp 0x0026f76c

; _Button ($A974) - poll input during menu tracking & icon dragging
hook_btn:
    bsr.w poll_and_sync
    lea 4(%sp), %a1
    clr.w (%a1)
    tst.b 0x0172.w                  ; MBState (bit 7: 1=up, 0=down)
    bmi.b 1f
    addq.b #1, (%a1)
1:
    moveq #2, %d1                   ; jcButton
    jmp 0x0026f6c8                  ; JOURNAL_DISPATCH

; ===================================================================
; poll_and_sync: dirty-frame send + M2IN/M2IR input poll + cursor redraw
; Preserves ALL registers. Guarded against recursion.
; ===================================================================
poll_and_sync:
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea in_hook(%pc), %a0
    tst.b (%a0)
    bne.w pas_done
    move.b #1, (%a0)

    ; Kick watchdog and keep MenuFlash disabled (no VBL IRQ to advance Ticks)
    move.w #1, 0xfffff0ba
    clr.w 0x0a24.w

    ; 1) Send framebuffer if changed or forced
    bsr.w maybe_send_frame

    ; 2) Poll host for queued input events: TX "M2IN"
    moveq #'M', %d0
    bsr.w uart_put
    moveq #'2', %d0
    bsr.w uart_put
    moveq #'I', %d0
    bsr.w uart_put
    moveq #'N', %d0
    bsr.w uart_put

    ; Wait for "M2IR" + count
    bsr.w uart_get
    cmpi.b #'M', %d0
    bne.w pas_clear_guard
    bsr.w uart_get
    cmpi.b #'2', %d0
    bne.w pas_clear_guard
    bsr.w uart_get
    cmpi.b #'I', %d0
    bne.w pas_clear_guard
    bsr.w uart_get
    cmpi.b #'R', %d0
    bne.w pas_clear_guard

    bsr.w uart_get
    move.l %d0, %d7                 ; event count (0..255)
    beq.w pas_clear_guard

    lea cursor_dirty(%pc), %a0
    clr.b (%a0)

ev_loop:
    ; Read 6-byte event record into event_buf
    lea event_buf(%pc), %a4
    moveq #5, %d6
1:
    bsr.w uart_get
    move.b %d0, (%a4)+
    dbra %d6, 1b

    lea event_buf(%pc), %a4
    move.b (%a4), %d0
    cmpi.b #'M', %d0
    beq.w handle_mouse
    cmpi.b #'K', %d0
    beq.w handle_keydown
    cmpi.b #'k', %d0
    beq.w handle_keyup
    cmpi.b #'F', %d0
    beq.w handle_force
    cmpi.b #'R', %d0
    beq.w handle_reboot
ev_next:
    subq.w #1, %d7
    bne.b ev_loop

    ; If cursor moved, redraw it right away so next frame has updated cursor!
    lea cursor_dirty(%pc), %a0
    tst.b (%a0)
    beq.b pas_check_after
    clr.b (%a0)
    move.b #0xff, 0x08ce.w          ; CrsrNew = true
    move.l 0x08ee.w, %a0            ; JCrsrTask
    move.l %a0, %d0
    beq.b pas_check_after
    jsr (%a0)
    ; Send updated frame immediately after cursor redraw for crisp feedback
    bsr.w maybe_send_frame
pas_check_after:

pas_clear_guard:
    lea in_hook(%pc), %a0
    clr.b (%a0)
pas_done:
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    rts

; --- Mouse event: 'M' btn x_hi x_lo y_hi y_lo ---
handle_mouse:
    moveq #0, %d1
    move.b 2(%a4), %d1
    lsl.w #8, %d1
    move.b 3(%a4), %d1              ; X
    cmpi.w #511, %d1
    bls.b 1f
    move.w #511, %d1
1:
    moveq #0, %d2
    move.b 4(%a4), %d2
    lsl.w #8, %d2
    move.b 5(%a4), %d2              ; Y
    cmpi.w #341, %d2
    bls.b 2f
    move.w #341, %d2
2:
    ; Update MTemp, RawMouse, Mouse if changed
    cmp.w 0x0832.w, %d1
    bne.b 3f
    cmp.w 0x0830.w, %d2
    beq.b 4f
3:
    move.w %d2, 0x0828.w            ; MTemp.v
    move.w %d1, 0x082a.w            ; MTemp.h
    move.w %d2, 0x082c.w            ; RawMouse.v
    move.w %d1, 0x082e.w            ; RawMouse.h
    move.w %d2, 0x0830.w            ; Mouse.v
    move.w %d1, 0x0832.w            ; Mouse.h
    lea cursor_dirty(%pc), %a0
    move.b #1, (%a0)
4:
    ; Check button transition (0x00=down, 0x80=up)
    move.b 1(%a4), %d0
    andi.b #0x80, %d0
    move.b 0x0172.w, %d1            ; previous MBState
    andi.b #0x80, %d1
    cmp.b %d0, %d1
    beq.w ev_next
    move.b %d0, 0x0172.w            ; update MBState
    addq.l #4, 0x016a.w             ; advance Ticks for debounce/double-click
    move.l 0x016a.w, 0x016e.w       ; MBTicks = Ticks
    tst.b %d0
    bmi.b 5f
    moveq #1, %d0                   ; mouseDown (1)
    bra.b 6f
5:
    moveq #2, %d0                   ; mouseUp (2)
6:
    move.l %d7, -(%sp)
    move.l %d0, %a0
    moveq #0, %d0
    .short 0xa02f                   ; _PostEvent
    move.l (%sp)+, %d7
    bra.w ev_next

; --- Key down: 'K' keycode ascii 0 0 0 ---
handle_keydown:
    moveq #0, %d2
    move.b 1(%a4), %d2              ; Mac virtual keycode (0..127)
    andi.b #0x7f, %d2
    lea 0x0174.w, %a0               ; KeyMap
    move.w %d2, %d1
    lsr.w #3, %d1
    bset.b %d2, 0(%a0, %d1.w)
    move.w %d2, %d0
    lsl.w #8, %d0
    move.b 2(%a4), %d0              ; (keycode<<8) | ascii
    move.l %d7, -(%sp)
    moveq #3, %d1
    move.l %d1, %a0                 ; keyDown (3)
    .short 0xa02f                   ; _PostEvent
    move.l (%sp)+, %d7
    bra.w ev_next

; --- Key up: 'k' keycode ascii 0 0 0 ---
handle_keyup:
    moveq #0, %d2
    move.b 1(%a4), %d2
    andi.b #0x7f, %d2
    lea 0x0174.w, %a0               ; KeyMap
    move.w %d2, %d1
    lsr.w #3, %d1
    bclr.b %d2, 0(%a0, %d1.w)
    move.w %d2, %d0
    lsl.w #8, %d0
    move.b 2(%a4), %d0
    move.l %d7, -(%sp)
    moveq #4, %d1
    move.l %d1, %a0                 ; keyUp (4)
    .short 0xa02f                   ; _PostEvent
    move.l (%sp)+, %d7
    bra.w ev_next

handle_force:
    lea force_redraw(%pc), %a0
    move.b #1, (%a0)
    bra.w ev_next

; Clean reboot into omni.net flash firmware (fixes flash shim's 0x00020008 typo)
handle_reboot:
    .short 0x46fc, 0x2700           ; move.w #$2700, %sr
    lea 0x1fffa, %sp
    move.w #0x2008, (%sp)
    move.l #0x00200008, 2(%sp)
    rte

; ===================================================================
; maybe_send_frame: hash 0x1A700..0x1FC80; send M2FC..FC2M if changed
; ===================================================================
maybe_send_frame:
    movem.l %d0-%d7/%a0-%a5, -(%sp)
    move.l #0x1a700, %a0
    move.w #(5472 - 1), %d1
    moveq #0, %d0
1:
    move.l (%a0)+, %d2
    rol.l #1, %d0
    eor.l %d2, %d0
    dbra %d1, 1b

    lea force_redraw(%pc), %a1
    tst.b (%a1)
    bne.b do_send_frame
    lea last_hash(%pc), %a2
    cmp.l (%a2), %d0
    beq.w msf_done

do_send_frame:
    clr.b (%a1)
    lea last_hash(%pc), %a2
    move.l %d0, (%a2)

    ; Emit "M2FC"
    moveq #'M', %d0
    bsr.w uart_put
    moveq #'2', %d0
    bsr.w uart_put
    moveq #'F', %d0
    bsr.w uart_put
    moveq #'C', %d0
    bsr.w uart_put

    ; Compact RLE encoder (literals 00..7F, repeat 80..BF)
    ; Same format decoded by host/m2_frame.py!
    move.l #0x1a700, %a3
    move.l #0x5580, %d7             ; 21888 bytes remaining
    move.l %a3, %a4                 ; literal start
    moveq #0, %d6                   ; pending literal count

enc_loop:
    tst.l %d7
    beq.w enc_finish
    move.b (%a3), %d4               ; first byte
    lea 1(%a3), %a0
    moveq #1, %d5                   ; run length
    move.l %d7, %d3
    subq.l #1, %d3
enc_run_scan:
    cmpi.l #66, %d5
    bge.b enc_run_done
    tst.l %d3
    beq.b enc_run_done
    cmp.b (%a0)+, %d4
    bne.b enc_run_done
    addq.l #1, %d5
    subq.l #1, %d3
    bra.b enc_run_scan
enc_run_done:
    cmpi.l #3, %d5
    blt.b enc_alt_setup
    tst.l %d6
    beq.b 1f
    bsr.w enc_flush_lits
1:
    move.l %d5, %d0
    subq.l #3, %d0
    ori.b #0x80, %d0
    bsr.w uart_put
    move.b %d4, %d0
    bsr.w uart_put
    adda.l %d5, %a3
    sub.l %d5, %d7
    move.l %a3, %a4
    moveq #0, %d6
    bra.b enc_loop

; 2-byte alternating pattern (0xC0..0xFF): shrinks 50% gray desktop ~15x!
enc_alt_setup:
    cmpi.l #2, %d7
    blt.w enc_lit_add
    move.b (%a3), %d4               ; byte A
    move.b 1(%a3), %d5              ; byte B
    cmp.b %d4, %d5
    beq.w enc_lit_add
    lea 2(%a3), %a0
    moveq #2, %d3                   ; matched count
    move.l %d7, %d1
    subq.l #2, %d1                  ; remaining bytes
    move.b %d4, %d2                 ; expected next byte (starts as A)
enc_alt_scan:
    cmpi.l #66, %d3
    bge.b enc_alt_done
    tst.l %d1
    beq.b enc_alt_done
    cmp.b (%a0)+, %d2
    bne.b enc_alt_done
    cmp.b %d4, %d2
    beq.b 2f
    move.b %d4, %d2
    bra.b 3f
2:
    move.b %d5, %d2
3:
    addq.l #1, %d3
    subq.l #1, %d1
    bra.b enc_alt_scan
enc_alt_done:
    cmpi.l #3, %d3
    blt.b enc_lit_add
    tst.l %d6
    beq.b 4f
    bsr.w enc_flush_lits
4:
    move.l %d3, %d0
    subq.l #3, %d0
    ori.b #0xc0, %d0
    bsr.w uart_put
    move.b %d4, %d0
    bsr.w uart_put
    move.b %d5, %d0
    bsr.w uart_put
    adda.l %d3, %a3
    sub.l %d3, %d7
    move.l %a3, %a4
    moveq #0, %d6
    bra.w enc_loop

enc_lit_add:
    addq.l #1, %a3
    subq.l #1, %d7
    addq.l #1, %d6
    cmpi.l #128, %d6
    bne.w enc_loop
    bsr.w enc_flush_lits
    move.l %a3, %a4
    moveq #0, %d6
    bra.w enc_loop

enc_finish:
    tst.l %d6
    beq.b enc_end
    bsr.w enc_flush_lits
enc_end:
    ; Emit "FC2M"
    moveq #'F', %d0
    bsr.w uart_put
    moveq #'C', %d0
    bsr.w uart_put
    moveq #'2', %d0
    bsr.w uart_put
    moveq #'M', %d0
    bsr.w uart_put
msf_done:
    movem.l (%sp)+, %d0-%d7/%a0-%a5
    rts

enc_flush_lits:
    move.l %d5, -(%sp)
    move.l %d6, %d0
    subq.l #1, %d0
    bsr.w uart_put
    move.l %a4, %a0
    move.l %d6, %d5
1:
    move.b (%a0)+, %d0
    bsr.w uart_put
    subq.l #1, %d5
    bne.b 1b
    move.l (%sp)+, %d5
    rts

; ===================================================================
; Watchdog-safe polled UART helpers (clobber D0/D1/A1/A2 only)
; ===================================================================
uart_put:
    andi.w #0xff, %d0
    move.l #0xfffff07c, %a1
    move.l #0xfffff032, %a2
1:
    move.w #1, 0xfffff0ba
    move.w (%a1), %d1
    beq.b 1b
    move.w %d0, (%a2)
    rts

uart_get:
    move.l #0xfffff073, %a1
1:
    move.w #1, 0xfffff0ba
    btst #0, (%a1)
    beq.b 1b
    move.w 0xfffff050, %d0
    andi.w #0xff, %d0
    rts

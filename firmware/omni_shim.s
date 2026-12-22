; omni.net M2 Mac hardware shim.
;
; Embedded in unused Sony driver ROM space in the patched RAM-resident ROM.
; Patched ROM entry points jump here with absolute JMPs.
;
; Handles:
;  - kicking the omni.net hardware watchdog (write 1 to 0xFFFFF0BA)
;  - UART progress markers (DTE 0xFFFFF07C status / 0xFFFFF032 data)
;  - VIA/IWM init stubs (no Mac hardware on omni.net)
;  - RAM fill that preserves the ROM/shim area
;  - host-backed, read-only .Sony floppy sectors over the DTE UART
;  - VBlank wait bypass, startup/event hooks, screen dump & firmware reboot

.text
.globl shim_via_init
.globl shim_iwm_init
.globl shim_ram_fill
.globl shim_sony_prime
.globl shim_sony_control
.globl shim_sony_status
.globl shim_set_appl_limit
.globl shim_delay
.globl shim_tick_count
.globl shim_event_hook
.globl shim_sys_error
.globl shim_deep_exception
.globl shim_deep_exception_continue
.globl shim_set_appl_base
.globl shim_launch_hook
.globl shim_app_main_hook

; ---------------------------------------------------------------
; print a NUL-terminated string at (%a0) to the DTE UART
; clobbers %d0/%d1/%a1/%a2
shim_puts:
    move.l #0xfffff07c, %a1
    move.l #0xfffff032, %a2
1:
    move.b (%a0)+, %d0
    beq 2f
    and.w #0xff, %d0
3:
    move.w (%a1), %d1
    beq 3b
    move.w %d0, (%a2)
    move.l #0xfffff0ba, %a2
    move.w #1, (%a2)
    move.l #0xfffff032, %a2
    bra 1b
2:
    rts

; send raw byte in low 8 bits of %d0 (no hex conversion)
shim_putraw:
    and.w #0xff, %d0
    move.l #0xfffff07c, %a1
    move.l #0xfffff032, %a2
3:
    move.w (%a1), %d1
    beq 3b
    move.w %d0, (%a2)
    move.l #0xfffff0ba, %a2
    move.w #1, (%a2)
    rts

; Send a 32-bit value big-endian as four raw UART bytes.
shim_putlongraw:
    move.l %d0, %d4
    move.l %d4, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    bsr.w shim_putraw
    move.l %d4, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    bsr.w shim_putraw
    move.l %d4, %d0
    lsr.l #8, %d0
    bsr.w shim_putraw
    move.l %d4, %d0
    bsr.w shim_putraw
    rts

; ---------------------------------------------------------------
; VIA_INIT replacement.  A3=0, A2=0x1A700 already set by
; SCREEN_BUF_INIT.  Disable watchdog, print marker, continue to
; patched IWM_INIT (which jumps to shim_iwm_init).
shim_via_init:
    move.l #0xfffff0ba, %a0
    move.w #1, (%a0)
    lea msg_via(%pc), %a0
    bsr.w shim_puts
    move.l #0xefe1fe, %a5
    move.l #0x000090ec, %a0
    jmp (%a0)

; IWM_INIT replacement.  Just print marker and continue at
; IWM_INIT_DONE with A0=0 (TST.B $1800(A0) is harmless).
shim_iwm_init:
    lea msg_iwm(%pc), %a0
    bsr.w shim_puts
    move.l #0, %a0
    move.l #0x00009116, %a1
    jmp (%a1)

; RAM_FILL_INIT replacement: fill 0x0000-0x8FFF and 0x1A000-0x1FFFF
; with 0xFF, preserving 0x19040.. (ROM + this shim).
; Then jump to stock continuation at 0x92BA (ROM_BASE+0x27A).
shim_ram_fill:
    move.l #0xfffff0ba, %a1
    move.l #0, %a0
    moveq #-1, %d1
    move.l #0x2400, %d0
1:
    move.l %d1, (%a0)+
    move.w #1, (%a1)
    sub.l #1, %d0
    bne 1b
    move.l #0x1a000, %a0
    move.l #0x1800, %d0
2:
    move.l %d1, (%a0)+
    move.w #1, (%a1)
    sub.l #1, %d0
    bne 2b
    ; clear icon-draw counter in the gap at 0x1A400
    move.l #0x1a400, %a0
    move.l #0, (%a0)
    lea msg_fill(%pc), %a0
    bsr.w shim_puts
    move.l #0x000092ba, %a0
    jmp (%a0)

; .Sony Prime: read-only virtual 400K disk through the host-side UART proxy.
; Device Manager entry convention: A0=IOParam, A1=DCE. Requests are served
; as 512-byte sectors with M2DR/M2DS framing; the image stays on the host.
shim_sony_prime:
    movem.l %d0-%d7/%a0-%a6, -(%a7)
    ; Accept the host's ~RST escape while floppy I/O is still active, before
    ; the Mac reaches GetNextEvent.
    bsr.w shim_check_abort
    lea msg_prime(%pc), %a0
    bsr.w shim_puts
    movem.l (%a7)+, %d0-%d7/%a0-%a6
    movem.l %d1-%d7/%a2-%a6, -(%a7)
    lea shim_disk_pb(%pc), %a2
    move.l %a0, (%a2)
    lea shim_disk_dce(%pc), %a2
    move.l %a1, (%a2)
    lea shim_disk_result(%pc), %a2
    clr.w (%a2)
    ; Advertise the selected drive as present, one-sided, write-protected.
    move.l 0x0134, %a0                ; SonyVars
    move.l %a0, %d0
    beq disk_status_ready
    move.l shim_disk_pb(%pc), %a1
    move.w 0x16(%a1), %d1             ; ioVRefNum: drive 1 or 2
    cmpi.w #2, %d1
    beq disk_status_drive2
    move.b #0xff, 0x4c(%a0)           ; drive 1 WriteProt
    move.b #2, 0x4d(%a0)              ; drive 1 DiskInPlace
    move.b #1, 0x4e(%a0)              ; drive 1 Installed
    move.b #0, 0x4f(%a0)              ; drive 1 is single-sided
    bra disk_status_ready
disk_status_drive2:
    move.b #0xff, 0x8e(%a0)           ; drive 2 WriteProt
    move.b #2, 0x8f(%a0)              ; drive 2 DiskInPlace
    move.b #1, 0x90(%a0)              ; drive 2 Installed
    move.b #0, 0x91(%a0)              ; drive 2 is single-sided
disk_status_ready:

    ; Only reads are supported; reject writes as write-protected.
    move.l shim_disk_pb(%pc), %a0
    moveq #0, %d0
    move.b 7(%a0), %d0
    cmpi.b #2, %d0
    beq disk_read_check
    lea shim_disk_result(%pc), %a2
    move.w #0xffd4, (%a2)             ; wPrErr (-44)
    lea msg_disk_write(%pc), %a0
    bsr.w shim_puts
    move.l shim_disk_pb(%pc), %a0
    move.b 7(%a0), %d0
    bsr.w shim_putraw
    move.l 0x24(%a0), %d0
    bsr.w shim_putlongraw
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    bra disk_prime_done

disk_read_check:
    move.l shim_disk_dce(%pc), %a1
    move.l 0x10(%a1), %d4              ; dCtlPosition, byte offset
    move.l shim_disk_pb(%pc), %a0
    move.l 0x24(%a0), %d5              ; ioReqCount
    move.l %d5, %d0
    move.w %d0, %d1
    and.w #0x1ff, %d1
    bne disk_param_error
    move.l %d4, %d0
    move.w %d0, %d1
    and.w #0x1ff, %d1
    bne disk_param_error
    move.l %d4, %d0
    add.l %d5, %d0
    bcs disk_param_error
    cmpi.l #0x64000, %d0               ; 400 KiB image end
    bhi disk_param_error

    move.l 0x20(%a0), %a4              ; destination buffer
    lsr.l #8, %d4
    lsr.l #1, %d4                      ; sector number
    move.l %d5, %d7                    ; remaining bytes
    move.l #0, 0x28(%a0)               ; ioActCount

disk_sector_loop:
    cmpi.l #0, %d7
    bne 1f
    lea msg_disk_zero(%pc), %a0
    bsr.w shim_puts
    bra disk_prime_done
1:

    ; Request: M2DR, sector number (u32 BE), length 512 (u16 BE).
    lea msg_disk_req(%pc), %a0
    bsr.w shim_puts
    move.l %d4, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    bsr.w shim_putraw
    move.l %d4, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    bsr.w shim_putraw
    move.l %d4, %d0
    lsr.l #8, %d0
    bsr.w shim_putraw
    move.l %d4, %d0
    bsr.w shim_putraw
    moveq #2, %d0
    bsr.w shim_putraw
    moveq #0, %d0
    bsr.w shim_putraw

    ; Reply header: M2DS, echoed sector (4 bytes), length 0x0200.
    bsr.w shim_uart_getbyte
    cmpi.b #'M', %d0
    bne disk_offline
    bsr.w shim_uart_getbyte
    cmpi.b #'2', %d0
    bne disk_offline
    bsr.w shim_uart_getbyte
    cmpi.b #'D', %d0
    bne disk_offline
    bsr.w shim_uart_getbyte
    cmpi.b #'S', %d0
    bne disk_offline
    ; Ignore the echoed sector number; requests are serialized.
    bsr.w shim_uart_getbyte
    bsr.w shim_uart_getbyte
    bsr.w shim_uart_getbyte
    bsr.w shim_uart_getbyte
    moveq #0, %d2
    bsr.w shim_uart_getbyte
    move.b %d0, %d2
    bsr.w shim_uart_getbyte
    cmpi.b #0, %d0
    bne disk_offline
    cmpi.b #2, %d2
    bne disk_offline

    move.w #511, %d3
disk_sector_rx:
    bsr.w shim_uart_getbyte
    move.b %d0, (%a4)+
    sub.w #1, %d3
    bpl disk_sector_rx

    move.l shim_disk_pb(%pc), %a0
    add.l #512, 0x28(%a0)              ; ioActCount
    move.l shim_disk_dce(%pc), %a1
    add.l #512, 0x10(%a1)              ; dCtlPosition
    add.l #1, %d4
    sub.l #512, %d7
    bra disk_sector_loop

disk_param_error:
    lea shim_disk_result(%pc), %a2
    move.w #0xffce, (%a2)             ; paramErr (-50)
    bra disk_prime_done
disk_offline:
    lea shim_disk_result(%pc), %a2
    move.w #0xffc0, (%a2)             ; offLinErr (-64)
disk_prime_done:
    movem.l (%a7)+, %d1-%d7/%a2-%a6
    moveq #0, %d0
    move.w shim_disk_result(%pc), %d0
    ext.l %d0
    move.l shim_disk_dce(%pc), %a1
    move.l 0x08fc, %a0               ; JIODone vector
    jmp (%a0)

; Read one UART byte, blocking until the DTE receive-ready bit is set.
; Kick the hardware watchdog (0xFFFFF0BA) while waiting so slow baud rates
; (e.g. 9600 baud, ~544 ms per 522-byte sector) cannot reset the device.
shim_uart_getbyte:
    move.l #0xfffff073, %a0
    move.l #0xfffff0ba, %a1
1:
    move.w #1, (%a1)
    btst #0, (%a0)
    beq 1b
    move.l #0xfffff050, %a0
    move.w (%a0), %d0
    and.w #0xff, %d0
    rts

; .Sony Control stub: accept Eject etc with noErr.
shim_sony_control:
    moveq #0, %d0
    move.l #0x0000a796, %a0      ; Sony_DiskDone
    jmp (%a0)

; .Sony Status: report the cached per-drive state and complete the request.
shim_sony_status:
    movem.l %d1-%d2/%a1-%a2, -(%sp)
    moveq #-18, %d0
    cmpi.w #8, 26(%a0)               ; drvStsCode
    bne status_done
    move.l 0x0134, %a1               ; SonyVars
    move.l %a1, %d1
    beq status_no_drive
    moveq #0, %d1
    move.w 0x16(%a0), %d1            ; ioVRefNum
    cmpi.w #1, %d1
    beq status_drive1
    cmpi.w #2, %d1
    beq status_drive2
status_no_drive:
    moveq #-56, %d0                  ; nsDrvErr
    bra status_done
status_drive1:
    st 0x19(%a1)                     ; Active = true
    move.w %d1, 0x12(%a1)            ; Drive = 1
    adda.w #0x4a, %a1
    bra status_copy
status_drive2:
    st 0x19(%a1)
    move.w %d1, 0x12(%a1)            ; Drive = 2
    adda.w #0x8c, %a1
status_copy:
    lea 28(%a0), %a2                 ; csParam
    moveq #10, %d2                   ; 11 words
status_copy_loop:
    move.w (%a1)+, (%a2)+
    dbra %d2, status_copy_loop
    moveq #0, %d0
status_done:
    movem.l (%sp)+, %d1-%d2/%a1-%a2
    jmp 0x0000a796                   ; Sony_DiskDone

; _SetApplLimit can be called by the disk boot block after InitApplZone.
; Clamp its requested limit below the RAM-resident ROM and return noErr.
shim_set_appl_limit:
    move.l %a0, -(%sp)
    movem.l %d0-%d7/%a1-%a2, -(%sp)
    lea msg_appl_limit(%pc), %a0
    bsr.w shim_puts
    move.l 40(%sp), %d0
    bsr.w shim_putlongraw
    lea 44(%sp), %a0
    move.l %a0, %d0
    bsr.w shim_putlongraw
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    movem.l (%sp)+, %d0-%d7/%a1-%a2
    movea.l (%sp)+, %a0
    movem.l %d1/%a1, -(%a7)
    cmpa.l #0x00009040, %a0
    bls 1f
    movea.l #0x00009040, %a0
1:
    move.l %a0, 0x0130
    moveq #0, %d0
    movem.l (%a7)+, %d1/%a1
    movem.l %d0-%d7/%a0-%a6, -(%a7)
    bsr.w shim_dump_screen
    movem.l (%a7)+, %d0-%d7/%a0-%a6
    jmp 0x0000bc8c

; _Delay ($A03B): advance software Ticks instead of waiting for absent
; VIA/VBL interrupts. A0 contains the requested tick count.
shim_delay:
    bsr.w shim_main_probe
    move.l 0x016a, %d0
    add.l %a0, %d0
    move.l %d0, 0x016a
    rts

; _TickCount: synthesize progress for code polling the software tick global.
; Recreate LEA 4(SP),A1 / MOVE.L Ticks,(A1) / MOVEQ #0,D1, then continue
; through the original journaling dispatcher.
shim_tick_count:
    bsr.w shim_main_probe
    lea 4(%sp), %a1
    addq.l #1, 0x016a
    move.l 0x016a, (%a1)
    moveq #0, %d1
    move.l shim_tick_continue(%pc), -(%sp)
    rts

; Instrument SetAppBase while preserving its original first two instructions.
; Report the requested application-zone base, then resume at its SUBA.
shim_set_appl_base:
    move.l %a0, -(%sp)
    movem.l %d0-%d7/%a0-%a5, -(%sp)
    lea msg_appl_base(%pc), %a0
    bsr.w shim_puts
    move.l 56(%sp), %d0
    bsr.w shim_putlongraw
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    movem.l (%sp)+, %d0-%d7/%a0-%a5
    movea.l (%sp)+, %a0
    movem.l %d3/%a2-%a6, -(%sp)
    move.l 0x02a6, %a6
    move.l shim_set_appl_base_continue(%pc), -(%sp)
    rts

; Mark entry into _Launch, reproduce its first two instructions, then continue.
shim_launch_hook:
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_launch(%pc), %a0
    bsr.w shim_puts
    lea 60(%sp), %a0
    move.l %a0, %d0
    bsr.w shim_putlongraw
    move.l 0x0908, %d0
    bsr.w shim_putlongraw
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    bsr.w shim_dump_screen
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    st 0x0902
    move.w 4(%a0), 0x0936
    move.l shim_launch_continue(%pc), -(%sp)
    rts

; Mark the System CODE 0 entry while preserving the original JSR (A3).
shim_app_main_hook:
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea shim_main_active(%pc), %a0
    move.b #1, (%a0)
    lea msg_app_main(%pc), %a0
    bsr.w shim_puts
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    ; Trace the first Finder startup traps and replace the 64K-ROM
    ; _MoreMasters entry with a working allocator.
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea shim_original_flush(%pc), %a1
    move.w 0x0464, (%a1)
    moveq #0x32, %d0
    lea shim_proxy_flush(%pc), %a0
    bsr.w shim_install_trap
    lea shim_original_initgraf(%pc), %a1
    move.w 0x04dc, (%a1)
    moveq #0x6e, %d0
    lea shim_proxy_initgraf(%pc), %a0
    bsr.w shim_install_trap
    lea shim_original_initfonts(%pc), %a1
    move.w 0x05fc, (%a1)
    move.w #0x00fe, %d0
    lea shim_proxy_initfonts(%pc), %a0
    bsr.w shim_install_trap
    lea shim_original_initwindows(%pc), %a1
    move.w 0x0624, (%a1)
    move.w #0x112, %d0
    lea shim_proxy_initwindows(%pc), %a0
    bsr.w shim_install_trap
    moveq #0x36, %d0
    lea shim_more_masters(%pc), %a0
    bsr.w shim_install_trap
    lea msg_dispatch_table(%pc), %a0
    bsr.w shim_puts
    moveq #0, %d0
    move.w 0x046c, %d0
    bsr.w shim_putlongraw
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    jsr (%a3)
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_app_return(%pc), %a0
    bsr.w shim_puts
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    move.l shim_app_main_continue(%pc), -(%sp)
    rts

; Install a ROM-resident handler in the shared 512-entry A-trap table.
; D0.W = trap number, A0 = handler address.
shim_install_trap:
    move.l %a0, %d1
    subi.l #0x00009040, %d1            ; fixed RAM-resident ROM base
    lsr.l #1, %d1                      ; 16-bit ROM offset/2, RAM flag clear
    and.w #0x01ff, %d0
    add.w %d0, %d0
    lea 0x0400, %a0
    move.w %d1, 0(%a0,%d0.w)
    rts

; Proxy traps: emit a marker, then tail-dispatch to the saved handler.
shim_proxy_flush:
    move.l #0, -(%sp)
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_trap_flush(%pc), %a0
    bsr.w shim_puts
    lea shim_original_flush(%pc), %a0
    bra.w shim_proxy_tail
shim_proxy_initgraf:
    move.l #0, -(%sp)
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_trap_initgraf(%pc), %a0
    bsr.w shim_puts
    ; The original trap return PC distinguishes direct _InitGraf calls from
    ; a misrouted trap that happens to resolve through this proxy.
    move.l 64(%sp), %d0
    bsr.w shim_putlongraw
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    lea shim_original_initgraf(%pc), %a0
    bra.w shim_proxy_tail
shim_proxy_initfonts:
    move.l #0, -(%sp)
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_trap_initfonts(%pc), %a0
    bsr.w shim_puts
    lea shim_original_initfonts(%pc), %a0
    bra.w shim_proxy_tail
shim_proxy_initwindows:
    move.l #0, -(%sp)
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_trap_initwindows(%pc), %a0
    bsr.w shim_puts
    lea shim_original_initwindows(%pc), %a0
shim_proxy_tail:
    moveq #0, %d0
    move.w (%a0), %d0
    move.l %d0, %d1
    btst #15, %d1
    bne proxy_ram_handler
    lsl.l #1, %d0
    add.l #0x00009040, %d0             ; fixed RAM-resident ROM base
    bra proxy_handler_ready
proxy_ram_handler:
    and.l #0x00007fff, %d0
    lsl.l #1, %d0
    add.l 0x02b2, %d0                  ; RAMBase
proxy_handler_ready:
    move.l %d0, 60(%sp)                ; replace the return-address placeholder
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    rts

; A036 (_MoreMasters) replacement for the 64K-ROM startup path.
; Finder CODE 1 invokes this repeatedly while decrementing its local 320
; master-pointer budget by ApplZone.moreMast. Preserve moreMast as the block
; size (64) and allocate one block on every call, as the Toolbox contract
; expects; six calls provide at least 320 pointers.
shim_more_masters:
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_more_masters(%pc), %a0
    bsr.w shim_puts
    move.l 0x02aa, %a6                 ; ApplZone
    moveq #0, %d0
    jsr 0x0000c296                     ; HMakeMoreMasters
    move.l %a1, %d0                    ; HMakeMoreMasters returns last MP in A1
    tst.l %d0
    beq more_masters_failed
    clr.w 0x0220                       ; MemErr = noErr
    bra more_masters_done
more_masters_failed:
    move.w #-108, 0x0220               ; MemErr = memFullErr
more_masters_done:
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    rts

; Capture one diagnostic frame if System CODE 0 reaches its tick/delay path.
shim_main_probe:
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea shim_main_active(%pc), %a0
    tst.b (%a0)
    beq main_probe_restore
    lea shim_main_frame_done(%pc), %a0
    tst.b (%a0)
    bne main_probe_restore
    move.b #1, (%a0)
    lea msg_main_probe(%pc), %a0
    bsr.w shim_puts
    bsr.w shim_dump_screen
main_probe_restore:
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    rts

; Keep a diagnostic breadcrumb if startup enters the ROM's fatal-error path,
; then resume after SysError's register-save instruction.
shim_sys_error:
    ; D0=40 (dsGreeting) is the "Welcome to Macintosh." dialog in DSAT.
    ; Let the stock SysError path draw it and auto-resume via RTS, dump a
    ; frame so the host sees the welcome screen, then clear D7 and return.
    cmpi.l #40, %d0
    bne 1f
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_sys_skip(%pc), %a0
    bsr.w shim_puts
    movem.l (%sp), %d0-%d7/%a0-%a6
    pea after_welcome(%pc)
    .short 0x48f9, 0xffff              ; MOVEM.L D0-D7/A0-A7,(0x0007FC80).L
    .long 0x0007fc80
    move.l shim_sys_error_continue(%pc), -(%sp)
    rts
after_welcome:
    bsr.w shim_dump_screen
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    moveq #0, %d7
    rts
1:
    move.l %d1, -(%sp)
    move.l %d0, -(%sp)
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea msg_sys_error(%pc), %a0
    bsr.w shim_puts
    ; Append raw 32-bit D0 (system error code) and caller PC for diagnosis.
    move.l 60(%sp), %d0
    bsr.w shim_putlongraw
    move.l 64(%sp), %d0
    bsr.w shim_putlongraw
    move.l %d7, %d4
    move.l %d4, %d0
    bsr.w shim_putlongraw
    move.l 68(%sp), %d0
    bsr.w shim_putlongraw
    ; Low-memory snapshot: SysZone, ApplZone, TheZone, BufPtr, ApplLimit,
    ; HeapEnd, MemTop, and ResErr, in that order.
    move.l 0x02a6, %d0
    bsr.w shim_putlongraw
    move.l 0x02aa, %d0
    bsr.w shim_putlongraw
    move.l 0x0118, %d0
    bsr.w shim_putlongraw
    move.l 0x010c, %d0
    bsr.w shim_putlongraw
    move.l 0x0130, %d0
    bsr.w shim_putlongraw
    move.l 0x0114, %d0
    bsr.w shim_putlongraw
    move.l 0x0108, %d0
    bsr.w shim_putlongraw
    move.l 0x0a60, %d0
    bsr.w shim_putlongraw
    move.l 0x0a54, %d0
    bsr.w shim_putlongraw
    move.l 0x0a58, %d0
    bsr.w shim_putlongraw
    move.l 0x0980, %d0
    bsr.w shim_putlongraw
    move.l 0x0988, %d0
    bsr.w shim_putlongraw
    move.l 0x0998, %d0
    bsr.w shim_putlongraw
    ; Application/resource-manager context for launch failures.
    move.l 0x0900, %d0
    bsr.w shim_putlongraw
    move.l 0x0934, %d0
    bsr.w shim_putlongraw
    move.l 0x03f6, %d0
    bsr.w shim_putlongraw
    lea msg_sys_stack(%pc), %a0
    bsr.w shim_puts
    lea 68(%sp), %a0                    ; stack as SysError hook was entered
    moveq #11, %d3
1:
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    dbra %d3, 1b
    lea msg_sys_name(%pc), %a0
    bsr.w shim_puts
    move.l #0x0ad8, %a0
    moveq #15, %d3
1:
    moveq #0, %d0
    move.b (%a0)+, %d0
    bsr.w shim_putraw
    dbra %d3, 1b
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    bsr.w shim_dump_screen
    ; First five longwords of each heap zone: bkLim, purgePtr, hndlr,
    ; freePtr, and zcbFree.
    move.l 0x02a6, %a0
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l 0x02aa, %a0
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    move.l (%a0)+, %d0
    bsr.w shim_putlongraw
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    addq.l #8, %sp
    move.l shim_sys_error_continue(%pc), -(%sp)
    rts

; ToDeepShit is reached directly by the 68000 exception-vector stubs, which
; branch to SysErr2 and bypass the SysError entry hook. Capture the BSR return
; address plus the stacked SR/PC before reproducing its register-save prologue.
shim_deep_exception:
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    lea shim_exception_once(%pc), %a0
    tst.b (%a0)
    bne shim_deep_exception_resume
    st (%a0)
    lea msg_deep_exception(%pc), %a0
    bsr.w shim_puts
    move.l 60(%sp), %d0                ; return PC in GenExcps (encodes vector)
    bsr.w shim_putlongraw
    move.l 64(%sp), %d0                ; stacked SR + high word of stacked PC
    bsr.w shim_putlongraw
    move.l 66(%sp), %d0                ; full stacked exception PC
    bsr.w shim_putlongraw
    ; Include nearby instruction words at the faulting PC. This is especially
    ; useful for line-F exceptions, which otherwise only identify the vector.
    move.l 66(%sp), %a0
    moveq #0, %d0
    move.w -4(%a0), %d0
    bsr.w shim_putlongraw
    moveq #0, %d0
    move.w -2(%a0), %d0
    bsr.w shim_putlongraw
    moveq #0, %d0
    move.w (%a0), %d0
    bsr.w shim_putlongraw
    moveq #0, %d0
    move.w 2(%a0), %d0
    bsr.w shim_putlongraw
    lea msg_qd_exception(%pc), %a0
    bsr.w shim_puts
    move.l %a5, %d0                     ; DrawLine A5 = portBits
    bsr.w shim_putlongraw
    move.l %a4, %d0                     ; current bitmap/drawing address
    bsr.w shim_putlongraw
    move.l %a6, %d0                     ; DrawLine local-frame pointer
    bsr.w shim_putlongraw
    lea 60(%sp), %a0                    ; stack at ToDeepShit hook entry
    move.l %a0, %d0
    bsr.w shim_putlongraw
    adda.l #10, %a0                     ; exception frame (6) + vector BSR (4)
    move.l %a0, %d0                     ; interrupted supervisor SP
    bsr.w shim_putlongraw
    move.l 0x0824, %d0                  ; ScrnBase
    bsr.w shim_putlongraw
    move.l 0x010c, %d0                  ; BufPtr
    bsr.w shim_putlongraw
    cmpa.l #0x00000010, %a5
    bcs shim_deep_exception_context_done
    cmpa.l #0x0001fff6, %a5
    bhi shim_deep_exception_context_done
    move.l 2(%a5), %d0                  ; portBits.baseAddr
    bsr.w shim_putlongraw
    moveq #0, %d0
    move.w 6(%a5), %d0                  ; portBits.rowBytes
    bsr.w shim_putlongraw
    moveq #0, %d0
    move.w 8(%a5), %d0                  ; portBits.bounds.top
    bsr.w shim_putlongraw
    moveq #0, %d0
    move.w 10(%a5), %d0                 ; portBits.bounds.left
    bsr.w shim_putlongraw
shim_deep_exception_context_done:
    moveq #13, %d0
    bsr.w shim_putraw
    moveq #10, %d0
    bsr.w shim_putraw
shim_deep_exception_resume:
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    .short 0x48f9, 0xffff              ; original MOVEM.L D0-D7/A0-A7,...
    .long 0x0007fc80                   ; ...,(0x0007FC80).L
    move.l shim_deep_exception_continue(%pc), -(%sp)
    rts

; Patched shared TBOX_GET_EVENT entry. GetNextEvent arrives with D0=0;
; EventAvail branches here with D0=-1. Reproduce LINK and the original
; MOVEM prologue, then resume at MOVE.L D0,D3.
shim_event_hook:
    link.w %a6, #0
    movem.l %d3/%a3, -(%a7)
    movem.l %d0-%d7/%a0-%a5, -(%a7)
    lea shim_event_once(%pc), %a0
    tst.b (%a0)
    bne 1f
    move.b #1, (%a0)
    lea msg_event(%pc), %a0
    bsr.w shim_puts
1:
    bsr.w shim_dump_screen
    bsr.w shim_check_abort
    movem.l (%a7)+, %d0-%d7/%a0-%a5
    move.l shim_gne_continue(%pc), -(%sp)
    rts

; "~RST" received from the host reboots into the omni.net firmware. The
; four-byte sequence avoids confusing stale loader/control bytes with reset.
shim_check_abort:
    move.l #0xfffff073, %a0
    btst #0, (%a0)
    beq abort_done
    move.l #0xfffff050, %a0
    move.w (%a0), %d0
    and.w #0xff, %d0
    lea shim_abort_state(%pc), %a0
    moveq #0, %d1
    move.b (%a0), %d1
    cmpi.b #0, %d1
    beq abort_idle
    cmpi.b #'R', %d0
    beq abort_r
    cmpi.b #'S', %d0
    beq abort_s
    cmpi.b #'T', %d0
    beq abort_t
abort_clear:
    move.b #0, (%a0)
    bra abort_done
abort_idle:
    cmpi.b #'~', %d0
    bne abort_done
    move.b #1, (%a0)
    bra abort_done
abort_r:
    cmpi.b #1, %d1
    bne abort_clear
    move.b #2, (%a0)
    bra abort_done
abort_s:
    cmpi.b #2, %d1
    bne abort_clear
    move.b #3, (%a0)
    bra abort_done
abort_t:
    cmpi.b #3, %d1
    bne abort_clear
    bra shim_reboot
abort_done:
    rts

; Compress screen buffer 0x1A700 into M2FC / token stream / FC2M.
; Token format: 00..7F = 1..128 literal bytes; 80..BF = 3..66 copies
; of the following byte; C0..FF = 3..66 alternating bytes from the next
; two-byte pattern. The decoder stops after producing exactly 21888 bytes.
shim_dump_screen:
    movem.l %d0-%d7/%a0-%a5, -(%a7)
    lea msg_cstart(%pc), %a0
    bsr.w shim_puts
    move.l #0x1a700, %a3
    move.l #0x5580, %d7
    move.l %a3, %a4
    moveq #0, %d6
compress_loop:
    cmpi.l #0, %d7
    beq compress_finish

    ; Detect a same-byte run, capped at 66 output bytes.
    moveq #0, %d4
    move.b (%a3), %d4
    move.l %a3, %a0
    lea 1(%a0), %a0
    moveq #1, %d5
    move.l %d7, %d3
    sub.l #1, %d3
repeat_scan:
    cmpi.l #66, %d5
    bge repeat_done
    cmpi.l #0, %d3
    beq repeat_done
    moveq #0, %d0
    move.b (%a0), %d0
    cmp.b %d4, %d0
    bne repeat_done
    add.l #1, %d5
    lea 1(%a0), %a0
    sub.l #1, %d3
    bra repeat_scan
repeat_done:
    cmpi.l #3, %d5
    blt alternate_setup
    move.l %d5, %d3
    cmpi.l #0, %d6
    beq repeat_emit
    bsr.w shim_flush_literals
repeat_emit:
    move.l %d3, %d0
    sub.l #3, %d0
    or.b #0x80, %d0
    bsr.w shim_putraw
    move.w %d4, %d0
    bsr.w shim_putraw
    adda.l %d3, %a3
    sub.l %d3, %d7
    move.l %a3, %a4
    moveq #0, %d6
    bra compress_loop

alternate_setup:
    ; Detect a two-byte alternating pattern, also capped at 66 bytes.
    cmpi.l #2, %d7
    blt literal_add
    moveq #0, %d4
    move.b (%a3), %d4
    moveq #0, %d5
    move.b 1(%a3), %d5
    cmp.b %d4, %d5
    beq literal_add
    move.l %a3, %a0
    lea 2(%a0), %a0
    moveq #2, %d3
    move.l %d7, %d1
    sub.l #2, %d1
    move.w %d4, %d2
alternate_scan:
    cmpi.l #66, %d3
    bge alternate_done
    cmpi.l #0, %d1
    beq alternate_done
    moveq #0, %d0
    move.b (%a0), %d0
    cmp.b %d2, %d0
    bne alternate_done
    cmp.b %d4, %d2
    beq alternate_expect_second
    move.w %d4, %d2
    bra alternate_matched
alternate_expect_second:
    move.w %d5, %d2
alternate_matched:
    add.l #1, %d3
    lea 1(%a0), %a0
    sub.l #1, %d1
    bra alternate_scan
alternate_done:
    cmpi.l #3, %d3
    blt literal_add
    move.l %d5, %d2
    cmpi.l #0, %d6
    beq alternate_emit
    bsr.w shim_flush_literals
alternate_emit:
    move.l %d3, %d0
    sub.l #3, %d0
    or.b #0xc0, %d0
    bsr.w shim_putraw
    move.w %d4, %d0
    bsr.w shim_putraw
    move.w %d2, %d0
    bsr.w shim_putraw
    adda.l %d3, %a3
    sub.l %d3, %d7
    move.l %a3, %a4
    moveq #0, %d6
    bra compress_loop

literal_add:
    lea 1(%a3), %a3
    sub.l #1, %d7
    add.l #1, %d6
    cmpi.l #128, %d6
    bne compress_loop
    bsr.w shim_flush_literals
    move.l %a3, %a4
    moveq #0, %d6
    bra compress_loop

compress_finish:
    cmpi.l #0, %d6
    beq compressed_end
    bsr.w shim_flush_literals
compressed_end:
    lea msg_cend(%pc), %a0
    bsr.w shim_puts
    movem.l (%a7)+, %d0-%d7/%a0-%a5
    rts

; Emit the pending literal run beginning at A4, with length D6 (1..128).
; Clobbers D0, D1, D5, A0-A2 only.
shim_flush_literals:
    move.l %d6, %d0
    sub.l #1, %d0
    bsr.w shim_putraw
    move.l %a4, %a0
    move.l %d6, %d5
literal_emit_loop:
    moveq #0, %d0
    move.b (%a0)+, %d0
    bsr.w shim_putraw
    sub.l #1, %d5
    bne literal_emit_loop
    rts

; Reboot into the omni.net flash firmware (same path as the ROM's
; reset exception handler at 0x202730): SP=0x1FFFA, SR=0x2008,
; PC=0x200008, RTE.
shim_reboot:
    lea 0x1fffa, %a7
    move.l #0x1fffa, %a0
    move.w #0x2008, (%a0)
    move.l #0x00200008, 2(%a0)
    rte

msg_via:
    .ascii "\r\n[VIA]\r\n"
    .byte 0
msg_iwm:
    .ascii "[IWM]\r\n"
    .byte 0
msg_fill:
    .ascii "[FILL]\r\n"
    .byte 0
msg_cstart:
    .ascii "M2FC"
    .byte 0
msg_cend:
    .ascii "FC2M"
    .byte 0
msg_disk_req:
    .ascii "M2DR"
    .byte 0
msg_prime:
    .ascii "[SP]\r\n"
    .byte 0
msg_disk_write:
    .ascii "[WR]"
    .byte 0
msg_disk_zero:
    .ascii "[ZE]\r\n"
    .byte 0
msg_event:
    .ascii "[EV]\r\n"
    .byte 0
msg_sys_error:
    .ascii "[SE]\r\n"
    .byte 0
msg_deep_exception:
    .ascii "[EX]"
    .byte 0
msg_qd_exception:
    .ascii "[QD]"
    .byte 0
msg_sys_skip:
    .ascii "[SKIP40]\r\n"
    .byte 0
msg_appl_base:
    .ascii "[AB]"
    .byte 0
msg_appl_limit:
    .ascii "[AL]"
    .byte 0
msg_launch:
    .ascii "[LN]\r\n"
    .byte 0
msg_app_main:
    .ascii "[GO]\r\n"
    .byte 0
msg_app_return:
    .ascii "[RET]\r\n"
    .byte 0
msg_more_masters:
    .ascii "[MM]\r\n"
    .byte 0
msg_trap_flush:
    .ascii "[T32]\r\n"
    .byte 0
msg_trap_initgraf:
    .ascii "[GRA]\r\n"
    .byte 0
msg_trap_initfonts:
    .ascii "[FNT]\r\n"
    .byte 0
msg_trap_initwindows:
    .ascii "[WIN]\r\n"
    .byte 0
msg_dispatch_table:
    .ascii "[DT]"
    .byte 0
msg_main_probe:
    .ascii "[TP]\r\n"
    .byte 0
msg_sys_name:
    .ascii "[NM]"
    .byte 0
msg_sys_stack:
    .ascii "[ST]"
    .byte 0
shim_abort_state:
    .byte 0
shim_event_once:
    .byte 0
    .align 2
shim_disk_pb:
    .long 0
shim_disk_dce:
    .long 0
shim_disk_result:
    .short 0
shim_gne_continue:
    .long 0
shim_tick_continue:
    .long 0
shim_sys_error_continue:
    .long 0
shim_deep_exception_continue:
    .long 0
shim_exception_once:
    .byte 0
    .align 2
shim_set_appl_base_continue:
    .long 0
shim_launch_continue:
    .long 0
shim_app_main_continue:
    .long 0
shim_main_active:
    .byte 0
shim_main_frame_done:
    .byte 0
    .align 2
shim_original_flush:
    .short 0
shim_original_initgraf:
    .short 0
shim_original_initfonts:
    .short 0
shim_original_initwindows:
    .short 0

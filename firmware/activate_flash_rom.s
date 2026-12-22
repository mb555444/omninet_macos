; Runtime-only entry for the Mac ROM stored at 0x264000.
; Upload and execute this tiny trampoline from RAM after vendor firmware boots.
; It initializes the Macintosh reset stack/status, then jumps to ROMBase+0x2A.
.text
.globl activate_flash_rom
activate_flash_rom:
    .short 0x46fc, 0x2700          ; move.w #$2700,%sr
    .short 0x2e7c                  ; movea.l #imm,%sp
    .long 0x00020000
    .short 0x4ef9                  ; jmp abs.l
    .long 0x0026402a

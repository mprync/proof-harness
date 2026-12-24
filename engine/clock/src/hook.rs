//! Look at a call's arguments, then jump to the real function as if nothing had happened.
//!
//! The jump keeps the stack and the return address, so this works for any signature, for variadic functions and for
//! `dlopen`, which searches from the library that called it.
use crate::{files, system};
use libc::{c_char, c_int};

/// The registers that held the call's first arguments.
#[derive(Clone, Copy)]
pub struct Call(*mut usize);

impl Call {
    pub unsafe fn number(self, index: usize) -> usize {
        *self.0.add(index)
    }

    pub unsafe fn int(self, index: usize) -> c_int {
        self.number(index) as c_int
    }

    /// Give the real function another argument.
    #[cfg(target_os = "linux")]
    pub unsafe fn set(self, index: usize, value: usize) {
        *self.0.add(index) = value;
    }

    pub unsafe fn text(self, index: usize) -> *const c_char {
        self.number(index) as *const c_char
    }
}

/// Return the address of the real function.
pub unsafe extern "C" fn before(args: *mut usize, index: usize) -> *const libc::c_void {
    if files::active() {
        files::quietly(|| {
            #[cfg(target_os = "linux")]
            system::settle(false);
            system::HOOKS[index](Call(args));
        });
    }
    if let Some(own) = system::replacement(index, Call(args)) {
        return own;
    }
    system::original(index)
}

#[cfg(target_arch = "aarch64")]
macro_rules! jump {
    ($index:expr) => {
        std::arch::naked_asm!(
            "stp x29, x30, [sp, #-96]!",
            "mov x29, sp",
            "stp x0, x1, [sp, #16]",
            "stp x2, x3, [sp, #32]",
            "stp x4, x5, [sp, #48]",
            "stp x6, x7, [sp, #64]",
            "str x8, [sp, #80]",
            "add x0, sp, #16",
            "mov x1, {index}",
            "bl {before}",
            "mov x16, x0",
            "ldp x0, x1, [sp, #16]",
            "ldp x2, x3, [sp, #32]",
            "ldp x4, x5, [sp, #48]",
            "ldp x6, x7, [sp, #64]",
            "ldr x8, [sp, #80]",
            "ldp x29, x30, [sp], #96",
            "br x16",
            index = const $index,
            before = sym $crate::hook::before,
        )
    };
}

#[cfg(target_arch = "x86_64")]
macro_rules! jump {
    ($index:expr) => {
        std::arch::naked_asm!(
            "push rax",
            "push r9",
            "push r8",
            "push rcx",
            "push rdx",
            "push rsi",
            "push rdi",
            "mov rdi, rsp",
            "mov esi, {index}",
            "call {before}",
            "mov r11, rax",
            "pop rdi",
            "pop rsi",
            "pop rdx",
            "pop rcx",
            "pop r8",
            "pop r9",
            "pop rax",
            "jmp r11",
            index = const $index,
            before = sym $crate::hook::before,
        )
    };
}
pub(crate) use jump;

/* JNI's jboolean is unsigned char; this probe uses no VM entry points or libc. */
__attribute__((visibility("default")))
unsigned char Java_ch_investai_terminal_DeviceQwen_supportsLocalBackend(void *env, void *clazz) {
    (void)env;
    (void)clazz;
#if defined(__aarch64__)
    return 1;
#else
    return 0;
#endif
}

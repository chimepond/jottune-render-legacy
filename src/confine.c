/*
 * Copyright (c) 2026 Nenad Micic
 * SPDX-License-Identifier: Apache-2.0
 *
 * Start one program under no_new_privs, a Landlock ruleset and a seccomp
 * filter. Linux only.
 *
 *   jottune-confine --probe
 *   jottune-confine [--partial] [--read PATH]... [--write FOLDER]...
 *                   [--connect PORT]... -- /absolute/program [ARG]...
 *
 * The program may read the --read paths, create and write regular files
 * below the --write folders and connect to the --connect TCP ports. It may
 * execute only itself and its ELF interpreter, create threads but no
 * processes, and signal only itself. It cannot remove or rename files,
 * change file modes, owners, times or extended attributes, listen for
 * connections, or reach into another process. Without --partial a
 * restriction this kernel cannot apply is an error; with it the remaining
 * restrictions still apply.
 */

#define _GNU_SOURCE
#include <elf.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <sched.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>

#if __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "the seccomp argument offsets below are little-endian"
#endif

#if defined(__x86_64__)
#define NATIVE_ARCH AUDIT_ARCH_X86_64
#elif defined(__aarch64__)
#define NATIVE_ARCH AUDIT_ARCH_AARCH64
#else
#define NATIVE_ARCH 0 /* no filter is written for this architecture */
#endif

#ifndef SECCOMP_RET_KILL_PROCESS
#define SECCOMP_RET_KILL_PROCESS 0x80000000U
#endif
#ifndef MSG_FASTOPEN
#define MSG_FASTOPEN 0x20000000
#endif

/* Syscalls numbered 424 and up have one number on every architecture, so
 * older kernel headers are enough to build this file. A call numbered above
 * the last one reviewed here answers ENOSYS, which libc reads as an older
 * kernel. */
enum {
    NR_pidfd_send_signal = 424, NR_io_uring_setup = 425,
    NR_io_uring_enter = 426, NR_io_uring_register = 427,
    NR_open_tree = 428, NR_move_mount = 429, NR_fsopen = 430,
    NR_fsconfig = 431, NR_fsmount = 432, NR_fspick = 433,
    NR_pidfd_open = 434, NR_clone3 = 435, NR_pidfd_getfd = 438,
    NR_process_madvise = 440, NR_mount_setattr = 442, NR_quotactl_fd = 443,
    NR_landlock_create_ruleset = 444, NR_landlock_add_rule = 445,
    NR_landlock_restrict_self = 446, NR_memfd_secret = 447,
    NR_process_mrelease = 448, NR_fchmodat2 = 452, NR_statmount = 457,
    NR_listmount = 458, NR_lsm_set_self_attr = 460, NR_setxattrat = 463,
    NR_getxattrat = 464, NR_listxattrat = 465, NR_removexattrat = 466,
    NR_open_tree_attr = 467, NR_file_getattr = 468, NR_file_setattr = 469,
    NR_listns = 470, NR_fchroot = 472, NR_LAST_REVIEWED = 472
};

/* The Landlock UAPI, spelled out for the same reason. */
enum {
    FS_EXECUTE = 1 << 0, FS_WRITE_FILE = 1 << 1, FS_READ_FILE = 1 << 2,
    FS_READ_DIR = 1 << 3, FS_MAKE_REG = 1 << 8,
    FS_ABI1 = (1 << 13) - 1, FS_REFER = 1 << 13, FS_TRUNCATE = 1 << 14,
    FS_IOCTL_DEV = 1 << 15,
    NET_BIND_TCP = 1 << 0, NET_CONNECT_TCP = 1 << 1,
    SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0, SCOPE_SIGNAL = 1 << 1,
    RULE_PATH_BENEATH = 1, RULE_NET_PORT = 2, CREATE_RULESET_VERSION = 1
};

struct ruleset_attr {
    uint64_t handled_access_fs;
    uint64_t handled_access_net; /* ABI 4 */
    uint64_t scoped;             /* ABI 6 */
};

struct path_beneath_attr {
    uint64_t allowed_access;
    int32_t parent_fd;
} __attribute__((packed));

struct net_port_attr {
    uint64_t allowed_access;
    uint64_t port;
};

enum { MAX_RULES = 256, EXIT_CONFINE = 126 };

static const char *read_paths[MAX_RULES], *write_paths[MAX_RULES];
static unsigned long ports[MAX_RULES];
static unsigned read_count, write_count, port_count;
static int partial;

static void fail(const char *what)
{
    fprintf(stderr, "jottune-confine: %s: %s\n", what, strerror(errno));
    exit(EXIT_CONFINE);
}

/* A restriction this kernel cannot apply. */
static void missing(const char *what)
{
    if (partial) return;
    fprintf(stderr, "jottune-confine: %s is unavailable on this kernel\n", what);
    exit(EXIT_CONFINE);
}

static int landlock_abi(void)
{
    long abi = syscall(NR_landlock_create_ruleset, NULL, 0, CREATE_RULESET_VERSION);
    return abi < 0 ? 0 : (int)abi;
}

static int seccomp_available(void)
{
    /* A NULL filter fails with EFAULT where filters exist, EINVAL elsewhere. */
    return NATIVE_ARCH != 0
        && prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, NULL, 0, 0) == -1
        && errno == EFAULT;
}

/* Copy the program's PT_INTERP path: 1 found, 0 static, -1 not ELF64. */
static int interpreter(const char *program, char *path, size_t size)
{
    Elf64_Ehdr header;
    int found = 0;
    int fd = open(program, O_RDONLY | O_CLOEXEC);

    if (fd < 0) fail(program);
    if (pread(fd, &header, sizeof header, 0) != (ssize_t)sizeof header
        || memcmp(header.e_ident, ELFMAG, SELFMAG) != 0
        || header.e_ident[EI_CLASS] != ELFCLASS64
        || header.e_phentsize != sizeof(Elf64_Phdr)) {
        close(fd);
        return -1;
    }
    for (unsigned i = 0; i < header.e_phnum && !found; ++i) {
        Elf64_Phdr segment;
        off_t at = (off_t)(header.e_phoff + (uint64_t)i * sizeof segment);

        if (pread(fd, &segment, sizeof segment, at) != (ssize_t)sizeof segment)
            break;
        if (segment.p_type != PT_INTERP) continue;
        if (segment.p_filesz == 0 || segment.p_filesz >= size
            || pread(fd, path, segment.p_filesz, (off_t)segment.p_offset)
               != (ssize_t)segment.p_filesz) {
            close(fd);
            return -1;
        }
        path[segment.p_filesz] = '\0';
        found = 1;
    }
    close(fd);
    return found;
}

static void allow_path(int ruleset, const char *path, uint64_t folder_access,
                       uint64_t file_access, uint64_t handled)
{
    struct path_beneath_attr rule;
    struct stat info;
    int fd = open(path, O_PATH | O_CLOEXEC);

    if (fd < 0) {
        if (errno == ENOENT || errno == ENOTDIR) return;
        fail(path);
    }
    if (fstat(fd, &info) != 0) fail(path);
    rule.allowed_access = (S_ISDIR(info.st_mode) ? folder_access : file_access) & handled;
    rule.parent_fd = fd;
    if (rule.allowed_access != 0
        && syscall(NR_landlock_add_rule, ruleset, RULE_PATH_BENEATH, &rule, 0) != 0)
        fail(path);
    close(fd);
}

static void restrict_files_and_ports(int abi, const char *program)
{
    struct ruleset_attr attr = {0};
    size_t attr_size = sizeof attr.handled_access_fs;
    char loader[4096];
    int ruleset;

    attr.handled_access_fs = FS_ABI1;
    if (abi >= 2) attr.handled_access_fs |= FS_REFER;
    if (abi >= 3) attr.handled_access_fs |= FS_TRUNCATE;
    if (abi >= 5) attr.handled_access_fs |= FS_IOCTL_DEV;
    if (abi >= 4) {
        attr.handled_access_net = NET_BIND_TCP | NET_CONNECT_TCP;
        attr_size = offsetof(struct ruleset_attr, scoped);
    }
    if (abi >= 6) {
        attr.scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL;
        attr_size = sizeof attr;
    }
    ruleset = (int)syscall(NR_landlock_create_ruleset, &attr, attr_size, 0);
    if (ruleset < 0) fail("Landlock ruleset");

    uint64_t handled = attr.handled_access_fs;
    uint64_t read_file = FS_READ_FILE;
    uint64_t write_file = FS_READ_FILE | FS_WRITE_FILE | FS_TRUNCATE;

    for (unsigned i = 0; i < read_count; ++i)
        allow_path(ruleset, read_paths[i], FS_READ_FILE | FS_READ_DIR, read_file, handled);
    for (unsigned i = 0; i < write_count; ++i)
        allow_path(ruleset, write_paths[i], write_file | FS_READ_DIR | FS_MAKE_REG,
                   write_file, handled);
    allow_path(ruleset, "/dev/null", 0, write_file, handled);

    /* Nothing else is executable, so the program cannot start a shell. */
    allow_path(ruleset, program, 0, FS_EXECUTE | FS_READ_FILE, handled);
    switch (interpreter(program, loader, sizeof loader)) {
    case 1:
        allow_path(ruleset, loader, 0, FS_EXECUTE | FS_READ_FILE, handled);
        break;
    case -1:
        fprintf(stderr, "jottune-confine: %s is not a 64-bit ELF program\n", program);
        exit(EXIT_CONFINE);
    }

    for (unsigned i = 0; abi >= 4 && i < port_count; ++i) {
        struct net_port_attr rule = { NET_CONNECT_TCP, ports[i] };

        if (syscall(NR_landlock_add_rule, ruleset, RULE_NET_PORT, &rule, 0) != 0)
            fail("Landlock port rule");
    }
    if (syscall(NR_landlock_restrict_self, ruleset, 0) != 0) fail("Landlock");
    close(ruleset);
}

static struct sock_filter filter[512];
static unsigned short filter_length;

static void emit(unsigned short code, unsigned char if_true,
                 unsigned char if_false, unsigned int k)
{
    if (filter_length == sizeof filter / sizeof *filter) abort();
    filter[filter_length++] = (struct sock_filter){ code, if_true, if_false, k };
}

#define LOAD(field) \
    emit(BPF_LD | BPF_W | BPF_ABS, 0, 0, (unsigned int)offsetof(struct seccomp_data, field))
#define IF_EQUAL(k, if_true, if_false) \
    emit(BPF_JMP | BPF_JEQ | BPF_K, if_true, if_false, (unsigned int)(k))
#define RETURN(action) emit(BPF_RET | BPF_K, 0, 0, (action))
#define ERRNO(code) (SECCOMP_RET_ERRNO | (code))
#define COUNT(list) (sizeof (list) / sizeof *(list))

/* The low half of a syscall argument; no value tested here is wider. */
static void load_argument(unsigned index)
{
    emit(BPF_LD | BPF_W | BPF_ABS, 0, 0,
         (unsigned int)(offsetof(struct seccomp_data, args) + index * sizeof(uint64_t)));
}

/* The kernel surface a decoder or encoder has no use for. */
static const int denied[] = {
    /* Other processes, namespaces, mounts and kernel services. */
    __NR_ptrace, __NR_process_vm_readv, __NR_process_vm_writev, __NR_kcmp,
    __NR_bpf, __NR_perf_event_open, __NR_userfaultfd,
    NR_io_uring_setup, NR_io_uring_enter, NR_io_uring_register,
    __NR_mount, __NR_umount2, __NR_pivot_root, __NR_chroot, NR_fchroot,
    __NR_unshare, __NR_setns, NR_listns, NR_open_tree, NR_open_tree_attr,
    NR_move_mount, NR_fsopen, NR_fsconfig, NR_fsmount, NR_fspick,
    NR_mount_setattr, NR_statmount, NR_listmount,
    __NR_open_by_handle_at, __NR_name_to_handle_at,
    __NR_init_module, __NR_finit_module, __NR_delete_module,
    __NR_kexec_load, __NR_reboot, __NR_swapon, __NR_swapoff, __NR_acct,
    __NR_keyctl, __NR_add_key, __NR_request_key, __NR_personality,
    __NR_settimeofday, __NR_clock_settime, __NR_clock_adjtime,
    __NR_adjtimex, __NR_sethostname, __NR_setdomainname, __NR_quotactl,
    NR_quotactl_fd, __NR_syslog, __NR_vhangup, NR_lsm_set_self_attr,
    __NR_execveat, __NR_memfd_create, NR_memfd_secret,
    NR_pidfd_open, NR_pidfd_send_signal, NR_pidfd_getfd,
    NR_process_madvise, NR_process_mrelease,
    __NR_sched_setaffinity, __NR_sched_setscheduler, __NR_sched_setparam,
    __NR_sched_setattr, __NR_setpriority, __NR_ioprio_set,
    __NR_migrate_pages, __NR_move_pages,
    /* Landlock has no rule for modes, owners, times, extended attributes
     * or watches, so they are refused for every path. */
    __NR_fchmod, __NR_fchmodat, NR_fchmodat2, __NR_fchown, __NR_fchownat,
    __NR_utimensat, __NR_truncate,
    __NR_setxattr, __NR_lsetxattr, __NR_fsetxattr, NR_setxattrat,
    __NR_removexattr, __NR_lremovexattr, __NR_fremovexattr, NR_removexattrat,
    __NR_getxattr, __NR_lgetxattr, __NR_fgetxattr, NR_getxattrat,
    __NR_listxattr, __NR_llistxattr, __NR_flistxattr, NR_listxattrat,
    NR_file_getattr, NR_file_setattr,
    __NR_inotify_init1, __NR_inotify_add_watch, __NR_fanotify_init,
    __NR_fanotify_mark,
    /* A stage connects out. listen() would pick a port without asking. */
    __NR_bind, __NR_listen, __NR_accept, __NR_accept4,
#ifdef __NR_fork
    __NR_fork,
#endif
#ifdef __NR_vfork
    __NR_vfork,
#endif
#ifdef __NR_kexec_file_load
    __NR_kexec_file_load,
#endif
#ifdef __NR_ioperm
    __NR_ioperm,
#endif
#ifdef __NR_iopl
    __NR_iopl,
#endif
#ifdef __NR_chmod
    __NR_chmod,
#endif
#ifdef __NR_chown
    __NR_chown,
#endif
#ifdef __NR_lchown
    __NR_lchown,
#endif
#ifdef __NR_utime
    __NR_utime,
#endif
#ifdef __NR_utimes
    __NR_utimes,
#endif
#ifdef __NR_futimesat
    __NR_futimesat,
#endif
#ifdef __NR_inotify_init
    __NR_inotify_init,
#endif
};

/* Signals stay inside this process. Its id survives the exec. */
static const int signalling[] = {
    __NR_kill, __NR_tgkill, __NR_tkill, __NR_rt_sigqueueinfo,
    __NR_rt_tgsigqueueinfo
};

/* Sending with MSG_FASTOPEN connects without the check on connect(). */
static const int sending[][2] = { /* call, index of its flags argument */
    { __NR_sendto, 3 }, { __NR_sendmsg, 2 }, { __NR_sendmmsg, 3 }
};

/* Terminal requests that feed input to, or take over, the user's terminal. */
static const unsigned int terminal_requests[] = {
    TIOCSTI, TIOCLINUX, TIOCCONS, TIOCSETD, TIOCSCTTY
};

static void restrict_syscalls(void)
{
    struct sock_fprog program;
    unsigned int self = (unsigned int)getpid();

    LOAD(arch);
    IF_EQUAL(NATIVE_ARCH, 1, 0);
    RETURN(SECCOMP_RET_KILL_PROCESS);
    LOAD(nr);
    /* Also the x32 table, whose numbers start at 0x40000000. */
    emit(BPF_JMP | BPF_JGT | BPF_K, 0, 1, NR_LAST_REVIEWED);
    RETURN(ERRNO(ENOSYS));
    for (size_t i = 0; i < COUNT(denied); ++i) {
        IF_EQUAL(denied[i], 0, 1);
        RETURN(ERRNO(EPERM));
    }

    /* clone3 hides its flags behind a pointer; libc falls back to clone. */
    IF_EQUAL(NR_clone3, 0, 1);
    RETURN(ERRNO(ENOSYS));
    IF_EQUAL(__NR_clone, 0, 5);
    LOAD(args[0]);
    emit(BPF_ALU | BPF_AND | BPF_K, 0, 0, CLONE_THREAD);
    IF_EQUAL(CLONE_THREAD, 0, 1);
    RETURN(SECCOMP_RET_ALLOW);
    RETURN(ERRNO(EPERM));

    if (port_count == 0) {
        IF_EQUAL(__NR_socket, 0, 1);
        RETURN(ERRNO(EACCES));
    } else {
        /* Plain TCP over IPv4 or IPv6, which is what the Landlock port
         * rules cover. MPTCP and SCTP are stream sockets they do not see. */
        IF_EQUAL(__NR_socket, 0, 11);
        LOAD(args[0]);
        IF_EQUAL(AF_INET, 1, 0);
        IF_EQUAL(AF_INET6, 0, 7);
        LOAD(args[1]);
        emit(BPF_ALU | BPF_AND | BPF_K, 0, 0, 0xf);
        IF_EQUAL(SOCK_STREAM, 0, 4);
        LOAD(args[2]);
        IF_EQUAL(0, 1, 0);
        IF_EQUAL(IPPROTO_TCP, 0, 1);
        RETURN(SECCOMP_RET_ALLOW);
        RETURN(ERRNO(EACCES));
    }
    for (size_t i = 0; i < COUNT(sending); ++i) {
        IF_EQUAL(sending[i][0], 0, 4);
        load_argument((unsigned)sending[i][1]);
        emit(BPF_JMP | BPF_JSET | BPF_K, 0, 1, MSG_FASTOPEN);
        RETURN(ERRNO(EPERM));
        RETURN(SECCOMP_RET_ALLOW);
    }

    /* Every request is compared; a match jumps to the refusal at the end. */
    IF_EQUAL(__NR_ioctl, 0, COUNT(terminal_requests) + 3);
    LOAD(args[1]);
    for (size_t i = 0; i < COUNT(terminal_requests); ++i)
        IF_EQUAL(terminal_requests[i], COUNT(terminal_requests) - i, 0);
    RETURN(SECCOMP_RET_ALLOW);
    RETURN(ERRNO(EPERM));

    /* Resource limits of this process only: pid 0 or its own id. */
    IF_EQUAL(__NR_prlimit64, 0, 5);
    LOAD(args[0]);
    IF_EQUAL(0, 1, 0);
    IF_EQUAL(self, 0, 1);
    RETURN(SECCOMP_RET_ALLOW);
    RETURN(ERRNO(EPERM));

    for (size_t i = 0; i < COUNT(signalling); ++i) {
        IF_EQUAL(signalling[i], 0, 4);
        LOAD(args[0]);
        IF_EQUAL(self, 0, 1);
        RETURN(SECCOMP_RET_ALLOW);
        RETURN(ERRNO(EPERM));
    }
    RETURN(SECCOMP_RET_ALLOW);

    program.len = filter_length;
    program.filter = filter;
    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program, 0, 0) != 0)
        fail("seccomp filter");
}

static void usage(void)
{
    fprintf(stderr,
            "usage: jottune-confine --probe\n"
            "       jottune-confine [--partial] [--read PATH]... [--write FOLDER]...\n"
            "                       [--connect PORT]... -- /absolute/program [ARG]...\n");
    exit(2);
}

int main(int argc, char **argv)
{
    const struct rlimit no_core = { 0, 0 };
    int i = 1;
    int abi = landlock_abi();

    if (argc == 2 && strcmp(argv[1], "--probe") == 0) {
        printf("landlock=%d seccomp=%d\n", abi, seccomp_available());
        return 0;
    }
    for (; i < argc && strcmp(argv[i], "--") != 0; ++i) {
        if (strcmp(argv[i], "--partial") == 0) {
            partial = 1;
        } else if (i + 1 >= argc) {
            usage();
        } else if (read_count == MAX_RULES || write_count == MAX_RULES
                   || port_count == MAX_RULES) {
            fprintf(stderr, "jottune-confine: more than %d rules of one kind\n", MAX_RULES);
            return EXIT_CONFINE;
        } else if (strcmp(argv[i], "--read") == 0) {
            read_paths[read_count++] = argv[++i];
        } else if (strcmp(argv[i], "--write") == 0) {
            write_paths[write_count++] = argv[++i];
        } else if (strcmp(argv[i], "--connect") == 0) {
            char *end;
            unsigned long port = strtoul(argv[++i], &end, 10);

            if (*end != '\0' || port < 1 || port > 65535) usage();
            ports[port_count++] = port;
        } else {
            usage();
        }
    }
    if (i + 1 >= argc || argv[i + 1][0] != '/') usage();
    const char *program = argv[i + 1];

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) fail("no_new_privs");
    if (setrlimit(RLIMIT_CORE, &no_core) != 0) fail("core limit");
    if (abi >= 1)
        restrict_files_and_ports(abi, program);
    else
        missing("Landlock");
    /* Before ABI 3 a file opened for reading can still be emptied. */
    if (abi < 3) missing("the Landlock truncation limit (Linux 6.2)");
    if (port_count != 0 && abi < 4) missing("the Landlock TCP port limit (Linux 6.7)");
    if (seccomp_available())
        restrict_syscalls();
    else
        missing("the seccomp filter");

    execv(program, argv + i + 1);
    fprintf(stderr, "jottune-confine: %s: %s\n", program, strerror(errno));
    return errno == ENOENT ? 127 : EXIT_CONFINE;
}

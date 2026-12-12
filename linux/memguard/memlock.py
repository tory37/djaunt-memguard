"""Best-effort mlockall, so the daemon's own pages are not swapped out."""
import resource

MCL_CURRENT = 1
MCL_FUTURE = 2


def address_space_bytes():
    with open("/proc/self/statm", encoding="ascii") as statm:
        return int(statm.read().split()[0]) * resource.getpagesize()


def lock_memory():
    """Returns a short description of the outcome."""
    soft_limit, _ = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    is_unlimited = soft_limit == resource.RLIM_INFINITY
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    # Under a finite limit, MCL_FUTURE would make later allocations fail.
    flags = MCL_CURRENT | MCL_FUTURE if is_unlimited else MCL_CURRENT
    if libc.mlockall(flags) == 0:
        return "memory locked"
    return (
        f"memory not locked: limit {soft_limit // 1048576} MB, "
        f"address space {address_space_bytes() // 1048576} MB"
    )

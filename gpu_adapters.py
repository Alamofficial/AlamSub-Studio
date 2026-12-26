import ctypes as c
from ctypes import wintypes as w
from uuid import UUID


class Desc(c.Structure):
    _fields_ = [
        ("description", c.c_wchar * 128),
        ("vendor", w.UINT), ("device", w.UINT), ("subsystem", w.UINT), ("revision", w.UINT),
        ("video_memory", c.c_size_t), ("system_memory", c.c_size_t), ("shared_memory", c.c_size_t),
        ("luid", c.c_uint64), ("flags", w.UINT),
    ]


def method(instance, index, result, *parameters):
    table = c.cast(instance, c.POINTER(c.POINTER(c.c_void_p)))[0]
    return c.WINFUNCTYPE(result, c.c_void_p, *parameters)(table[index])


def adapters():
    """Use DXGI adapter ordinals, which are also used by DirectML's device_id."""
    factory = c.c_void_p()
    query = c.WinDLL("dxgi").CreateDXGIFactory1
    query.argtypes = [c.c_void_p, c.POINTER(c.c_void_p)]
    query.restype = c.c_long
    iid = (c.c_ubyte * 16).from_buffer_copy(UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le)
    if query(iid, c.byref(factory)) != 0:
        return []
    result = []
    try:
        enum = method(factory, 12, c.c_long, w.UINT, c.POINTER(c.c_void_p))
        for index in range(32):
            device = c.c_void_p()
            if enum(factory, index, c.byref(device)) != 0 or not device:
                break
            try:
                detail = Desc()
                get_desc = method(device, 10, c.c_long, c.POINTER(Desc))
                if get_desc(device, c.byref(detail)) == 0 and not detail.flags & 2:
                    result.append((index, detail.description, detail.vendor, detail.video_memory))
            finally:
                method(device, 2, w.ULONG)(device)
    finally:
        method(factory, 2, w.ULONG)(factory)
    return result

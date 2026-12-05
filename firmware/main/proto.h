#pragma once
/* docs/protocol.md と対応 */
#define PROTO_VERSION 1

enum {
    T_KBD = 0x01, T_MOUSE_REL = 0x02, T_MOUSE_ABS = 0x03, T_RELEASE_ALL = 0x04, T_PING = 0x05, T_CONSUMER = 0x06, T_SYSTEM = 0x07,
    T_MSC_ENABLE = 0x10, T_MEDIA = 0x11,
    T_FS_LIST = 0x20, T_FS_READ = 0x21, T_FS_WRITE = 0x22, T_FS_DELETE = 0x23, T_FS_FORMAT = 0x24,
    T_RESP = 0x80, T_EVENT_LED = 0x81, T_LOG = 0x82, T_EVENT_USB = 0x83, T_EVENT_MEDIA = 0x84,
};

enum {
    ST_OK = 0, ST_ERR = 1, ST_BAD_REQUEST = 2, ST_BUSY = 3, ST_NOT_FOUND = 4, ST_NO_SPACE = 5, ST_DISABLED = 6,
};

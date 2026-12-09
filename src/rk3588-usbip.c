/*
 * Opt-in USB/IP export bridge for the shared RK3588/RK3539 OTG gadget.
 *
 * Experimental local-experiment device (not intended for upstream): it
 * provides a USB bus for the emulated "rk3588-otg-gadget" device and
 * exports that gadget over a TCP socket using the USB/IP wire protocol
 * implemented by the kernel's tools/usb/usbip (subset: OP_REQ_DEVLIST,
 * OP_REQ_IMPORT, USBIP_CMD_SUBMIT/RET_SUBMIT, USBIP_CMD_UNLINK).
 *
 *   -M rk3539,usbip-server=on   (then -device rk3588-otg-gadget,
 *   -M rk3588,usbip-server=on    bus=rk3539-usbip.0 / rk3588-usbip.0)
 *
 * A host-side client (stock `usbip attach` or scripts/test-rk3539-usbip.py)
 * imports the gadget as if it were a real USB device.  Control transfers
 * are forwarded to the guest's DWC3 model; bulk transfers follow the same
 * path.  Packets the gadget NAKs (endpoint not armed yet) are held and
 * retried, matching usbip-host semantics (NAK is never reported on the
 * wire).
 *
 * Deliberate limits: one client at a time, no isochronous transfers, no
 * DEVLIST interface detail beyond one interface, loopback-only default
 * bind address.  QEMU USB core semantics that matter here:
 *  - usb_handle_packet() leaves a NAK'd packet in USB_PACKET_SETUP state
 *    so it may be re-submitted (usb_process_one() consumes the NAK flag);
 *  - a synchronous completion leaves the packet in USB_PACKET_COMPLETE
 *    and does NOT call the port complete op -- the HCD (here: this file)
 *    must finish it itself;
 *  - an ASYNC completion arrives later via USBPortOps.complete.
 */
#include "qemu/osdep.h"
#include "qemu/main-loop.h"
#include "qemu/timer.h"
#include "qemu/sockets.h"
#include "hw/usb/usb.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/sysbus.h"
#include "qom/object.h"
#include "qapi/error.h"

#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>

#define TYPE_RK_USBIP "rk-usbip-bridge"
OBJECT_DECLARE_SIMPLE_TYPE(RkUsbipBridge, RK_USBIP)

#define RK_USBIP_VERSION      0x0111
#define OP_REQ_DEVLIST        0x8005
#define OP_REP_DEVLIST        0x0005
#define OP_REQ_IMPORT         0x8003
#define OP_REP_IMPORT         0x0003
#define USBIP_CMD_SUBMIT      1
#define USBIP_RET_SUBMIT      3
#define USBIP_CMD_UNLINK      4
#define USBIP_RET_UNLINK      4

#define RK_USBIP_HDR          48    /* basic(20) + union payload, padded */
#define RK_USBIP_RX_CAP       (RK_USBIP_HDR + 0x10000 + 0x100)
#define RK_USBIP_RETRY_NS     200000   /* 200 us between NAK retries */
#define RK_USBIP_MAX_SLICES   1024     /* OUT continuation guard */

typedef struct RkUsbipTx {
    QTAILQ_ENTRY(RkUsbipTx) next;
    uint8_t *buf;
    size_t len, pos;
} RkUsbipTx;

typedef struct RkUsbipUrb {
    USBPacket packet;
    QTAILQ_ENTRY(RkUsbipUrb) next;
    struct RkUsbipBridge *s;
    uint32_t seqnum, devid, dir;
    uint8_t ep;
    bool control;
    uint8_t setup[8];
    uint8_t *buffer;        /* OUT source / IN destination */
    uint32_t length;        /* total URB length */
    uint32_t offset;        /* bytes committed (OUT) or received (IN) */
    unsigned slices;
    bool nak_hold;
    bool unlink_sent;
} RkUsbipUrb;

typedef struct RkUsbipBridge {
    SysBusDevice parent_obj;
    USBBus bus;
    USBPort port;
    char *address;
    uint32_t portno;
    int listen_fd, client_fd;
    uint8_t rx[RK_USBIP_RX_CAP];
    size_t rx_len;
    QTAILQ_HEAD(, RkUsbipUrb) urbs;
    QTAILQ_HEAD(, RkUsbipTx) tx;
    QEMUTimer *retry;
} RkUsbipBridge;

/* ------------------------------------------------------------------ */
/* endian helpers: USB/IP header fields are network byte order, USB    */
/* setup packet bytes are little endian on the wire.                   */
/* ------------------------------------------------------------------ */

static void put_be16(uint8_t *p, uint16_t v)
{
    p[0] = v >> 8;
    p[1] = v;
}

static void put_be32(uint8_t *p, uint32_t v)
{
    p[0] = v >> 24;
    p[1] = v >> 16;
    p[2] = v >> 8;
    p[3] = v;
}

static uint16_t get_be16(const uint8_t *p)
{
    return ((uint16_t)p[0] << 8) | p[1];
}

static uint32_t get_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | p[3];
}

static uint64_t get_le64(const uint8_t *p)
{
    uint64_t v = 0;

    for (int i = 7; i >= 0; i--) {
        v = (v << 8) | p[i];
    }
    return v;
}

/* ------------------------------------------------------------------ */
/* TX queue: replies may not fit the socket buffer; queue and drain    */
/* from a write handler so the main loop never blocks.                 */
/* ------------------------------------------------------------------ */

static void rk_usbip_tx_flush(RkUsbipBridge *s);

static void rk_usbip_accept(void *opaque);

static void rk_usbip_read(void *opaque);

static void rk_usbip_write(void *opaque)
{
    RkUsbipBridge *s = opaque;

    rk_usbip_tx_flush(s);
}

static void rk_usbip_tx_flush(RkUsbipBridge *s)
{
    while (s->client_fd >= 0) {
        RkUsbipTx *tx = QTAILQ_FIRST(&s->tx);
        ssize_t n;

        if (!tx) {
            break;
        }
        n = write(s->client_fd, tx->buf + tx->pos, tx->len - tx->pos);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                break;
            }
            /* peer went away */
            qemu_set_fd_handler(s->client_fd, rk_usbip_read, NULL, s);
            return;
        }
        tx->pos += n;
        if (tx->pos == tx->len) {
            QTAILQ_REMOVE(&s->tx, tx, next);
            g_free(tx->buf);
            g_free(tx);
        }
    }
    if (s->client_fd >= 0) {
        qemu_set_fd_handler(s->client_fd, rk_usbip_read,
                            QTAILQ_EMPTY(&s->tx) ? NULL : rk_usbip_write, s);
    }
}

static void rk_usbip_send(RkUsbipBridge *s, const void *buf, size_t len)
{
    RkUsbipTx *tx = g_new(RkUsbipTx, 1);

    tx->buf = g_memdup2(buf, len);
    tx->len = len;
    tx->pos = 0;
    QTAILQ_INSERT_TAIL(&s->tx, tx, next);
    rk_usbip_tx_flush(s);
}

/* ------------------------------------------------------------------ */
/* URB lifecycle                                                       */
/* ------------------------------------------------------------------ */

static int rk_usbip_status(int usb_status)
{
    switch (usb_status) {
    case USB_RET_SUCCESS:
        return 0;
    case USB_RET_NODEV:
        return -19;              /* ENODEV */
    case USB_RET_STALL:
        return -32;              /* EPIPE */
    case USB_RET_BABBLE:
        return -75;              /* EOVERFLOW */
    case USB_RET_IOERROR:
        return -5;               /* EIO */
    default:
        return -71;              /* EPROTO */
    }
}

static void rk_usbip_urb_free(RkUsbipUrb *u)
{
    QTAILQ_REMOVE(&u->s->urbs, u, next);
    usb_packet_cleanup(&u->packet);
    g_free(u->buffer);
    g_free(u);
}

static void rk_usbip_arm_retry(RkUsbipBridge *s)
{
    timer_mod(s->retry, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
              RK_USBIP_RETRY_NS);
}

static void rk_usbip_send_ret_submit(RkUsbipBridge *s, RkUsbipUrb *u,
                                     int status, int actual)
{
    uint8_t *buf;
    size_t data_len = (status == 0 && u->dir && actual > 0) ? actual : 0;
    size_t len = RK_USBIP_HDR + data_len;

    buf = g_malloc0(len);
    put_be32(buf + 0, USBIP_RET_SUBMIT);
    put_be32(buf + 4, u->seqnum);
    put_be32(buf + 8, u->devid);
    put_be32(buf + 12, u->dir);
    put_be32(buf + 16, u->ep);
    put_be32(buf + 20, (uint32_t)status);
    put_be32(buf + 24, (uint32_t)actual);
    /* start_frame, number_of_packets, error_count stay 0; 8 pad bytes */
    if (data_len) {
        memcpy(buf + RK_USBIP_HDR, u->buffer, data_len);
    }
    rk_usbip_send(s, buf, len);
    g_free(buf);
}

static void rk_usbip_submit_slice(RkUsbipUrb *u);

/* Completion for both sync returns (HCD duty) and port complete (ASYNC). */
static void rk_usbip_urb_done(RkUsbipUrb *u)
{
    RkUsbipBridge *s = u->s;
    USBPacket *p = &u->packet;
    int st = p->status;


    if (u->unlink_sent) {
        rk_usbip_urb_free(u);
        return;
    }
    if (st == USB_RET_SUCCESS) {
        if (!u->dir && u->offset + p->actual_length < u->length) {
            /* Short OUT slice: the gadget's TRB filled up; commit what it
             * took and continue with the remainder once it rearms. */
            u->offset += p->actual_length;
            rk_usbip_submit_slice(u);
            return;
        }
        u->offset += p->actual_length;
        rk_usbip_send_ret_submit(s, u, 0, u->offset);
    } else {
        rk_usbip_send_ret_submit(s, u, rk_usbip_status(st), 0);
    }
    rk_usbip_urb_free(u);
}

static void rk_usbip_submit_slice(RkUsbipUrb *u)
{
    RkUsbipBridge *s = u->s;
    USBDevice *dev = s->port.dev;
    USBPacket *p = &u->packet;
    USBEndpoint *ep;
    int pid = u->dir ? USB_TOKEN_IN : USB_TOKEN_OUT;

    if (!dev || !dev->attached) {
        rk_usbip_send_ret_submit(s, u, -19, 0);
        rk_usbip_urb_free(u);
        return;
    }
    if (dev->state != USB_STATE_DEFAULT) {
        /* A real host resets the port after connect and before
         * enumeration; without it usb_handle_packet() asserts. */
        usb_device_reset(dev);
    }
    if (++u->slices > RK_USBIP_MAX_SLICES) {
        rk_usbip_send_ret_submit(s, u, -5, 0);
        rk_usbip_urb_free(u);
        return;
    }
    ep = usb_ep_get(dev, pid, u->ep);
    if (!ep) {
        rk_usbip_send_ret_submit(s, u, -32, 0);
        rk_usbip_urb_free(u);
        return;
    }

    usb_packet_setup(p, pid, ep, 0, u->seqnum, false, false);
    if (u->control) {
        p->parameter = get_le64(u->setup);
    }
    usb_packet_addbuf(p, u->buffer + u->offset, u->length - u->offset);
    u->nak_hold = false;
    usb_handle_packet(dev, p);

    if (p->status == USB_RET_ASYNC) {
        return;                  /* port complete callback finishes it */
    }
    if (p->status == USB_RET_NAK) {
        u->nak_hold = true;
        rk_usbip_arm_retry(s);
        return;
    }
    rk_usbip_urb_done(u);        /* synchronous completion */
}

static void rk_usbip_retry_tick(void *opaque)
{
    RkUsbipBridge *s = opaque;
    RkUsbipUrb *u, *unext;

    QTAILQ_FOREACH_SAFE(u, &s->urbs, next, unext) {
        if (u->nak_hold) {
            rk_usbip_submit_slice(u);
        }
    }
    QTAILQ_FOREACH(u, &s->urbs, next) {
        if (u->nak_hold) {
            rk_usbip_arm_retry(s);
            return;
        }
    }
}

static void rk_usbip_port_attach(USBPort *port)
{
}

static void rk_usbip_port_detach(USBPort *port)
{
    RkUsbipBridge *s = port->opaque;
    RkUsbipUrb *u, *unext;

    /* Guest pulled the gadget off: fail everything still outstanding. */
    QTAILQ_FOREACH_SAFE(u, &s->urbs, next, unext) {
        if (u->unlink_sent) {
            rk_usbip_urb_free(u);
            continue;
        }
        if (usb_packet_is_inflight(&u->packet)) {
            usb_cancel_packet(&u->packet);
        }
        rk_usbip_send_ret_submit(s, u, -19, 0);
        rk_usbip_urb_free(u);
    }
}

static void rk_usbip_port_wakeup(USBPort *port)
{
    RkUsbipBridge *s = port->opaque;

    rk_usbip_arm_retry(s);
}

static void rk_usbip_port_complete(USBPort *port, USBPacket *p)
{
    RkUsbipBridge *s = port->opaque;
    RkUsbipUrb *u;

    QTAILQ_FOREACH(u, &s->urbs, next) {
        if (&u->packet == p) {
            rk_usbip_urb_done(u);
            return;
        }
    }
}

/* ------------------------------------------------------------------ */
/* protocol handling                                                   */
/* ------------------------------------------------------------------ */

static void rk_usbip_fill_device(uint8_t *desc)
{
    /* struct usbip_usb_device: path[256], busid[32], busnum/devnum/speed
     * (u32 BE), idVendor/idProduct/bcdDevice (u16 BE), 6 x u8. */
    memset(desc, 0, 312);
    strcpy((char *)desc, "/sys/devices/platform/rk-usbip/1-1");
    strcpy((char *)desc + 256, "1-1");
    put_be32(desc + 288, 1);                    /* busnum */
    put_be32(desc + 292, 1);                    /* devnum */
    put_be32(desc + 296, 3);                    /* USB_SPEED_HIGH */
    put_be16(desc + 300, 0x2207);               /* Rockchip */
    put_be16(desc + 302, 0x353a);               /* rk rig gadget */
    put_be16(desc + 304, 0x0100);               /* bcdDevice */
    desc[306] = 0xff;                           /* bDeviceClass */
    desc[307] = 0;                              /* bDeviceSubClass */
    desc[308] = 0;                              /* bDeviceProtocol */
    desc[309] = 1;                              /* bConfigurationValue */
    desc[310] = 1;                              /* bNumConfigurations */
    desc[311] = 1;                              /* bNumInterfaces */
}

static void rk_usbip_handle_devlist(RkUsbipBridge *s)
{
    uint8_t buf[RK_USBIP_HDR + 312 + 4 + 4];
    size_t off = 0;

    memset(buf, 0, sizeof(buf));
    put_be16(buf + off, RK_USBIP_VERSION); off += 2;
    put_be16(buf + off, OP_REP_DEVLIST); off += 2;
    put_be32(buf + off, 0); off += 4;            /* status */
    put_be32(buf + off, 1); off += 4;            /* exported devices */
    rk_usbip_fill_device(buf + off); off += 312;
    put_be32(buf + off, 1); off += 4;            /* interfaces */
    buf[off++] = 0xff;                           /* vendor-specific class */
    buf[off++] = 0;
    buf[off++] = 0;
    buf[off++] = 0;                              /* padding */
    rk_usbip_send(s, buf, off);
}

static void rk_usbip_handle_import(RkUsbipBridge *s, const uint8_t *req)
{
    uint8_t buf[RK_USBIP_HDR + 312];
    char busid[33];

    memcpy(busid, req + 8, 32);
    busid[32] = 0;
    memset(buf, 0, sizeof(buf));
    put_be16(buf, RK_USBIP_VERSION);
    put_be16(buf + 2, OP_REP_IMPORT);
    put_be32(buf + 4, 0);                        /* status: OK */
    rk_usbip_fill_device(buf + 8);               /* op_common is 8 bytes */
    rk_usbip_send(s, buf, 8 + 312);
}

static void rk_usbip_handle_submit(RkUsbipBridge *s, const uint8_t *msg)
{
    RkUsbipUrb *u = g_new0(RkUsbipUrb, 1);
    uint32_t tlen = get_be32(msg + 24);

    u->s = s;
    u->seqnum = get_be32(msg + 4);
    u->devid = get_be32(msg + 8);
    u->dir = get_be32(msg + 12);
    u->ep = get_be32(msg + 16) & 0xf;
    u->control = (u->ep == 0);
    memcpy(u->setup, msg + 40, 8);
    u->length = tlen;
    u->buffer = g_malloc(MAX(tlen, 1u));
    if (u->dir == 0 && tlen) {
        memcpy(u->buffer, msg + RK_USBIP_HDR, tlen);
    }
    usb_packet_init(&u->packet);
    QTAILQ_INSERT_TAIL(&s->urbs, u, next);
    rk_usbip_submit_slice(u);
}

static void rk_usbip_handle_unlink(RkUsbipBridge *s, const uint8_t *msg)
{
    uint32_t cmd_seq = get_be32(msg + 4);
    uint32_t target = get_be32(msg + 20);
    uint8_t buf[RK_USBIP_HDR];
    RkUsbipUrb *u, *unext;

    QTAILQ_FOREACH_SAFE(u, &s->urbs, next, unext) {
        if (u->seqnum != target) {
            continue;
        }
        if (usb_packet_is_inflight(&u->packet)) {
            usb_cancel_packet(&u->packet);
        }
        rk_usbip_urb_free(u);
        break;
    }
    memset(buf, 0, sizeof(buf));
    put_be32(buf + 0, USBIP_RET_UNLINK);
    put_be32(buf + 4, cmd_seq);
    put_be32(buf + 8, get_be32(msg + 8));        /* devid echo */
    put_be32(buf + 12, get_be32(msg + 12));
    put_be32(buf + 16, get_be32(msg + 16));
    put_be32(buf + 20, 0);                        /* status: unlinked */
    rk_usbip_send(s, buf, sizeof(buf));
}

static void rk_usbip_client_close(RkUsbipBridge *s)
{
    RkUsbipUrb *u, *unext;
    RkUsbipTx *tx, *tnext;

    if (s->client_fd >= 0) {
        qemu_set_fd_handler(s->client_fd, NULL, NULL, NULL);
        close(s->client_fd);
        s->client_fd = -1;
    }
    QTAILQ_FOREACH_SAFE(u, &s->urbs, next, unext) {
        if (usb_packet_is_inflight(&u->packet)) {
            usb_cancel_packet(&u->packet);
        }
        rk_usbip_urb_free(u);
    }
    QTAILQ_FOREACH_SAFE(tx, &s->tx, next, tnext) {
        QTAILQ_REMOVE(&s->tx, tx, next);
        g_free(tx->buf);
        g_free(tx);
    }
    s->rx_len = 0;
    timer_del(s->retry);
    /* Resume accepting; a fresh client starts a fresh session. */
    qemu_set_fd_handler(s->listen_fd, rk_usbip_accept, NULL, s);
}

static void rk_usbip_read(void *opaque)
{
    RkUsbipBridge *s = opaque;
    ssize_t n;

    for (;;) {
        if (s->rx_len >= RK_USBIP_RX_CAP) {
            /* A single message cannot legitimately fill the buffer. */
            rk_usbip_client_close(s);
            return;
        }
        n = read(s->client_fd, s->rx + s->rx_len, RK_USBIP_RX_CAP - s->rx_len);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                break;
            }
            rk_usbip_client_close(s);
            return;
        }
        if (n == 0) {
            rk_usbip_client_close(s);
            return;
        }
        s->rx_len += n;
    }

    /* Consume as many complete messages as are buffered.  URB messages
     * start with their 32-bit command; everything else is an op_common
     * (version + 16-bit opcode). */
    while (s->client_fd >= 0 && s->rx_len >= 8) {
        uint8_t *msg = s->rx;
        uint32_t first = get_be32(msg);
        size_t need;

        if (first == USBIP_CMD_SUBMIT || first == USBIP_CMD_UNLINK) {
            uint32_t tlen = 0;

            if (s->rx_len < RK_USBIP_HDR) {
                return;
            }
            if (first == USBIP_CMD_SUBMIT) {
                tlen = get_be32(msg + 24);
                if (tlen > 0x10000) {
                    rk_usbip_client_close(s);
                    return;
                }
                need = RK_USBIP_HDR + (get_be32(msg + 12) == 0 ? tlen : 0);
            } else {
                need = RK_USBIP_HDR;
            }
            if (s->rx_len < need) {
                return;
            }
            if (first == USBIP_CMD_SUBMIT) {
                rk_usbip_handle_submit(s, msg);
            } else {
                rk_usbip_handle_unlink(s, msg);
            }
        } else {
            uint16_t op;

            if (get_be16(msg) != RK_USBIP_VERSION) {
                rk_usbip_client_close(s);
                return;
            }
            op = get_be16(msg + 2);
            if (op == OP_REQ_DEVLIST) {
                need = 8;
            } else if (op == OP_REQ_IMPORT) {
                need = 40;
            } else {
                rk_usbip_client_close(s);
                return;
            }
            if (s->rx_len < need) {
                return;
            }
            if (op == OP_REQ_DEVLIST) {
                rk_usbip_handle_devlist(s);
            } else {
                rk_usbip_handle_import(s, msg);
            }
        }
        s->rx_len -= need;
        if (s->rx_len) {
            memmove(s->rx, s->rx + need, s->rx_len);
        }
    }
}

static void rk_usbip_accept(void *opaque)
{
    RkUsbipBridge *s = opaque;
    struct sockaddr_in sa;
    socklen_t sl = sizeof(sa);
    int fd, one = 1;

    fd = accept(s->listen_fd, (struct sockaddr *)&sa, &sl);
    if (fd < 0) {
        return;
    }
    if (s->client_fd >= 0) {
        /* One client at a time, like usbipd. */
        close(fd);
        return;
    }
    qemu_set_blocking(fd, false, NULL);
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    s->client_fd = fd;
    s->rx_len = 0;
    qemu_set_fd_handler(s->listen_fd, NULL, NULL, s);
    qemu_set_fd_handler(fd, rk_usbip_read, NULL, s);
}

/* ------------------------------------------------------------------ */
/* device plumbing                                                     */
/* ------------------------------------------------------------------ */

static USBPortOps rk_usbip_port_ops = {
    .attach = rk_usbip_port_attach,
    .detach = rk_usbip_port_detach,
    .wakeup = rk_usbip_port_wakeup,
    .complete = rk_usbip_port_complete,
};

static USBBusOps rk_usbip_bus_ops = {
    /* no companion registration, no bus-level wakeup dispatch */
};

static void rk_usbip_realize(DeviceState *dev, Error **errp)
{
    RkUsbipBridge *s = RK_USBIP(dev);
    struct sockaddr_in sa;
    int fd;

    QTAILQ_INIT(&s->urbs);
    QTAILQ_INIT(&s->tx);
    s->client_fd = -1;
    s->listen_fd = -1;
    if (!s->address) {
        s->address = g_strdup("127.0.0.1");
    }
    s->retry = timer_new_ns(QEMU_CLOCK_VIRTUAL, rk_usbip_retry_tick, s);

    usb_bus_new(&s->bus, sizeof(s->bus), &rk_usbip_bus_ops, dev);
    usb_register_port(&s->bus, &s->port, s, 0, &rk_usbip_port_ops,
                      USB_SPEED_MASK_HIGH);

    fd = qemu_socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        error_setg_errno(errp, errno, "rk-usbip-bridge: socket");
        return;
    }
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_port = htons(s->portno);
    if (!inet_aton(s->address, &sa.sin_addr)) {
        error_setg(errp, "rk-usbip-bridge: invalid address '%s'",
                   s->address);
        close(fd);
        return;
    }
    socket_set_fast_reuse(fd);
    if (bind(fd, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
        error_setg_errno(errp, errno,
                         "rk-usbip-bridge: bind %s:%u",
                         s->address, s->portno);
        close(fd);
        return;
    }
    if (listen(fd, 1) < 0) {
        error_setg_errno(errp, errno, "rk-usbip-bridge: listen");
        close(fd);
        return;
    }
    if (!qemu_set_blocking(fd, false, errp)) {
        close(fd);
        return;
    }
    s->listen_fd = fd;
    qemu_set_fd_handler(fd, rk_usbip_accept, NULL, s);
}

static void rk_usbip_finalize(Object *obj)
{
    RkUsbipBridge *s = RK_USBIP(obj);

    if (s->client_fd >= 0) {
        rk_usbip_client_close(s);
    }
    if (s->listen_fd >= 0) {
        qemu_set_fd_handler(s->listen_fd, NULL, NULL, NULL);
        close(s->listen_fd);
    }
    timer_free(s->retry);
    g_free(s->address);
}

static const Property rk_usbip_props[] = {
    DEFINE_PROP_STRING("address", RkUsbipBridge, address),
    DEFINE_PROP_UINT32("port", RkUsbipBridge, portno, 3240),
};

static void rk_usbip_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);

    dc->realize = rk_usbip_realize;
    device_class_set_props(dc, rk_usbip_props);
}

static const TypeInfo rk_usbip_info = {
    .name = TYPE_RK_USBIP,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(RkUsbipBridge),
    .instance_finalize = rk_usbip_finalize,
    .class_init = rk_usbip_class_init,
};

static void rk_usbip_register(void)
{
    type_register_static(&rk_usbip_info);
}

type_init(rk_usbip_register)

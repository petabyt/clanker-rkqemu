/*
 * Host keyboard fallback for the Rockchip HDMI-CEC virtual TV.
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "hw/core/qdev.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "standard-headers/linux/input-event-codes.h"
#include "ui/input.h"
#include "rk3588-hdmi.h"

#define TYPE_CEC_REMOTE "cec-remote"
OBJECT_DECLARE_SIMPLE_TYPE(CecRemoteState, CEC_REMOTE)

struct CecRemoteState {
    DeviceState parent_obj;
    struct RkHdmiState *hdmi;
    QemuInputHandlerState *input;
    QEMUTimer *repeat;
    unsigned int active_key;
    uint8_t button;
    bool sent;
    bool held[KEY_CNT];
};

static void cec_remote_stop(CecRemoteState *s)
{
    timer_del(s->repeat);
    rk_hdmi_cec_release(s->hdmi);
    s->active_key = 0;
    s->sent = false;
}

static void cec_remote_press(void *opaque)
{
    CecRemoteState *s = opaque;
    bool direction = s->button >= 1 && s->button <= 4;

    if (!s->sent || direction) {
        s->sent |= rk_hdmi_cec_press(s->hdmi, s->button, s->sent);
    }
    if (!s->sent || direction) {
        /* Retry a busy inbox; otherwise keep the CEC receiver's hold alive. */
        timer_mod(s->repeat, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) +
                  (s->sent ? 100 : 10));
    }
}

static void cec_remote_key(DeviceState *dev, QemuConsole *src,
                           QemuInputEvent *evt)
{
    CecRemoteState *s = CEC_REMOTE(dev);
    unsigned int key = evt->key.key;
    uint8_t button;

    switch (key) {
    case KEY_ENTER:
    case KEY_KPENTER:
        button = 0x00;
        break;
    case KEY_UP:
        button = 0x01;
        break;
    case KEY_DOWN:
        button = 0x02;
        break;
    case KEY_LEFT:
        button = 0x03;
        break;
    case KEY_RIGHT:
        button = 0x04;
        break;
    case KEY_BACKSPACE:
        button = 0x0d;
        break;
    default:
        return;
    }

    if (!evt->key.down) {
        s->held[key] = false;
        if (key == s->active_key) {
            cec_remote_stop(s);
        }
        return;
    }
    if (s->held[key]) {
        return;
    }
    s->held[key] = true;
    /* A CEC initiator has one active user-control command at a time. */
    cec_remote_stop(s);
    s->active_key = key;
    s->button = button;
    cec_remote_press(s);
}

static const QemuInputHandler cec_remote_input = {
    .name = "HDMI-CEC remote",
    .mask = INPUT_EVENT_MASK_KEY,
    .event = cec_remote_key,
    .fallback = true,
};

static void cec_remote_realize(DeviceState *dev, Error **errp)
{
    CecRemoteState *s = CEC_REMOTE(dev);
    BusState *bus = qdev_get_parent_bus(dev);

    s->hdmi = RK3588_HDMI(bus->parent);
    s->repeat = timer_new_ms(QEMU_CLOCK_VIRTUAL, cec_remote_press, s);
    rk_hdmi_cec_set_keyboard(s->hdmi, true);
    s->input = qemu_input_handler_register(dev, &cec_remote_input);
}

static void cec_remote_unrealize(DeviceState *dev)
{
    CecRemoteState *s = CEC_REMOTE(dev);

    qemu_input_handler_unregister(s->input);
    cec_remote_stop(s);
    timer_free(s->repeat);
    rk_hdmi_cec_set_keyboard(s->hdmi, false);
}

static void cec_remote_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    dc->bus_type = TYPE_RK_HDMI_CEC_BUS;
    dc->desc = "HDMI-CEC remote (fallback for host keyboard input)";
    dc->hotpluggable = false;
    dc->realize = cec_remote_realize;
    dc->unrealize = cec_remote_unrealize;
    set_bit(DEVICE_CATEGORY_INPUT, dc->categories);
}

static const TypeInfo cec_remote_type = {
    .name = TYPE_CEC_REMOTE,
    .parent = TYPE_DEVICE,
    .instance_size = sizeof(CecRemoteState),
    .class_init = cec_remote_class_init,
};

static void cec_remote_register_types(void)
{
    type_register_static(&cec_remote_type);
}
type_init(cec_remote_register_types)

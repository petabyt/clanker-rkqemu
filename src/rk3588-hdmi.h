#ifndef RK3588_HDMI_H
#define RK3588_HDMI_H

#define TYPE_RK3588_HDMI "rk3588-dw-hdmi-qp"
#define TYPE_RK_HDMI_CEC_BUS "rk-hdmi-cec-bus"
#define RK3588_HDMI(obj) OBJECT_CHECK(struct RkHdmiState, (obj), \
                                     TYPE_RK3588_HDMI)

struct RkHdmiState;
void rk_hdmi_cec_set_keyboard(struct RkHdmiState *s, bool enabled);
bool rk_hdmi_cec_press(struct RkHdmiState *s, uint8_t button, bool repeat);
void rk_hdmi_cec_release(struct RkHdmiState *s);

#endif

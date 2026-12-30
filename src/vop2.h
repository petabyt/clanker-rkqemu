#ifndef RK3588_VOP2_H
#define RK3588_VOP2_H

#define TYPE_RK3588_VOP2 "rk3588-vop2"
typedef struct RkVop2State RkVop2State;
#define RK3588_VOP2(obj) OBJECT_CHECK(struct RkVop2State, (obj), \
                                     TYPE_RK3588_VOP2)

bool rk3538_vop_scanout(RkVop2State *s, uint32_t *addr, uint32_t *pitch,
                        uint32_t *width, uint32_t *height,
                        uint32_t *dst_width, uint32_t *dst_height, bool *rb_swap);

#endif

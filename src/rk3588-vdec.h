#ifndef RK3588_VDEC_H
#define RK3588_VDEC_H

#include "rk3588-iommu.h"

void rk3588_create_vdec(DeviceState *gic, RkIommuState *iommu,
                       hwaddr base, unsigned spi);

#endif

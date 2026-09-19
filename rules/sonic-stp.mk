# STP package
#
STP_VERSION = 1.0.0
export STP_VERSION

STP = stp_$(STP_VERSION)_$(CONFIGURED_ARCH).deb
$(STP)_SRC_PATH = $(SRC_PATH)/sonic-stp
$(STP)_DEPENDS += $(LIBSWSSCOMMON_DEV)
$(STP)_RDEPENDS += $(LIBSWSSCOMMON)
SONIC_DPKG_DEBS += $(STP)

# SWITCHDEV mode: compile stpd/stpsync with SWITCHDEV_FLAG so getPortSpeed()
# reads kernel/CONFIG_DB instead of APP_DB and the APPL_DB telemetry writes are
# suppressed by the libswsscommon guard. Stock ASIC path unchanged (flag unset).
ifeq ($(ENABLE_SWITCHDEV),y)
$(STP)_BUILD_ENV = DEB_CPPFLAGS_APPEND="-DSWITCHDEV_FLAG"
endif

STP_DBG = stp-dbg_$(STP_VERSION)_$(CONFIGURED_ARCH).deb
$(STP_DBG)_DEPENDS += $(STP)
$(STP_DBG)_RDEPENDS += $(STP)
$(eval $(call add_derived_package,$(STP),$(STP_DBG)))

export STP

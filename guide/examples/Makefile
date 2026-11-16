SAMPLES := ../../third_party/qnx/rpi-hw-samples
BUILD := build/aarch64le
CC := qcc -Vgcc_ntoaarch64le
CFLAGS := -std=c17 -Wall -Wextra -Wpedantic -Wconversion -Wshadow -Werror -O2 -g
CPPFLAGS := -D_POSIX_C_SOURCE=200809L -isystem $(SAMPLES)/common/rpi_gpio/public \
            -isystem $(SAMPLES)/common/rpi_i2c/public
LIBRARIES := $(SAMPLES)/common/rpi_gpio/build/aarch64le-debug/librpi_gpio.a \
             $(SAMPLES)/common/rpi_i2c/build/aarch64le-debug/librpi_i2c.a

.PHONY: all libraries
all: libraries $(BUILD)/climate-naive $(BUILD)/climate-timeout

libraries:
	$(MAKE) -C $(SAMPLES)/common/rpi_gpio all
	$(MAKE) -C $(SAMPLES)/common/rpi_i2c all

$(BUILD)/%: %.c climate.c climate.h $(LIBRARIES) | libraries
	mkdir -p $(BUILD)
	$(CC) $(CPPFLAGS) $(CFLAGS) $< climate.c $(LIBRARIES) -o $@

$(LIBRARIES): | libraries

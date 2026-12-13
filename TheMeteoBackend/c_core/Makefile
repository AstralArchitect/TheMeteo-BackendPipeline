CC = gcc
WEATHER_PREFIX ?= /home/matth/miniconda3/envs/weather
CFLAGS = -O3 -march=native -flto -ffast-math -fno-finite-math-only -fno-math-errno -fopenmp -shared -fPIC -Wall -Wextra -std=c11 \
         -Iinclude -Isrc/core -Isrc/short_term -Isrc/short_term/ifs -Isrc/mid_term -Isrc/mid_term/ifs -I$(WEATHER_PREFIX)/include
LDFLAGS = -flto -L$(WEATHER_PREFIX)/lib -Wl,-rpath,$(WEATHER_PREFIX)/lib -leccodes -laec -lm

SRCS = \
	src/core/context.c \
	src/core/grib_decoder.c \
	src/core/physics.c \
	src/core/serializer.c \
	src/core/stats_ens.c \
	src/short_term/short_term_common.c \
	src/short_term/short_term_history.c \
	src/short_term/short_term_interp.c \
	src/short_term/short_term_wmo.c \
	src/short_term/ifs/ifs_short_grib.c \
	src/short_term/ifs/ifs_short.c \
	src/mid_term/mid_term_common.c \
	src/mid_term/mid_term_wmo.c \
	src/mid_term/mid_term_interp.c \
	src/mid_term/ifs/ifs_mid_grib.c \
	src/mid_term/ifs/ifs_mid.c

HEADERS = \
	include/themeteo_api.h \
	include/themeteo_types.h \
	include/themeteo_grib.h \
	include/themeteo_physics.h \
	include/themeteo_serializer.h \
	include/themeteo_stats.h \
	include/themeteo_wmo.h \
	src/core/context_internal.h \
	src/short_term/short_term_common.h \
	src/short_term/ifs/ifs_short_internal.h \
	src/mid_term/mid_term_common.h \
	src/mid_term/ifs/ifs_mid_internal.h

TARGET = libthemeteo.so

all: $(TARGET)

$(TARGET): $(SRCS) $(HEADERS)
	$(CC) $(CFLAGS) $(SRCS) $(LDFLAGS) -o $(TARGET)

clean:
	rm -f $(TARGET)

.PHONY: all clean

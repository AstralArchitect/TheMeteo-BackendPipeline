CC = gcc
CFLAGS = -O3 -fno-semantic-interposition -shared -fPIC -Wall -Wextra -std=c11
LDFLAGS = -laec -lm

TARGET = libaero_grib.so
SRC = aero_grib.c

all: $(TARGET)

$(TARGET): $(SRC)
	$(CC) $(CFLAGS) $(SRC) -o $(TARGET) $(LDFLAGS)

clean:
	rm -f $(TARGET)

.PHONY: all clean

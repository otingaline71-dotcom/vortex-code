cmake_minimum_required(VERSION 3.10)
project(hello_ev3 CXX)

set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_CXX_COMPILER arm-linux-gnueabi-g++)

# Корень EV3-API (ev3.h + libev3api.a), задайте через EV3_API_ROOT.
if(DEFINED ENV{EV3_API_ROOT})
    set(EV3_API_ROOT "$ENV{EV3_API_ROOT}")
else()
    set(EV3_API_ROOT "/opt/c4ev3")
endif()

if(NOT EXISTS "${EV3_API_ROOT}/include/ev3.h")
    message(FATAL_ERROR
        "EV3-API не найден. Установите https://github.com/c4ev3/EV3-API и укажите:\n"
        "  export EV3_API_ROOT=/путь/к/EV3-API\n"
        "  cmake -B build -S .\n"
        "  cmake --build build\n"
        "Подробнее: plugins/README.md"
    )
endif()

add_executable(hello_ev3 main.cpp)

target_include_directories(hello_ev3 PRIVATE "${EV3_API_ROOT}/include")
target_link_directories(hello_ev3 PRIVATE "${EV3_API_ROOT}/lib")
target_link_libraries(hello_ev3 PRIVATE ev3api)

target_compile_options(hello_ev3 PRIVATE
    -Os -march=armv5te -mtune=arm926ej-s -static-libstdc++ -static-libgcc)

# RBF-лаунчер для стоковой прошивки создаётся командой:
#   vortex ev3 build examples/hello_ev3

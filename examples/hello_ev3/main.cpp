// Пример программы для LEGO EV3 на C++ (c4ev3 / EV3-API).
// Мотор вперёд 3 оборота, пауза, назад.

#include <ev3.h>

// Ведущий мотор подключён к порту B.
static const uint8_t MOTOR_PORT = OUT_B;

// 3 оборота = 3 * 360 = 1080 градусов.
static const int DEGREES = 3 * 360;
static const int SPEED = 50;

int main() {
    InitEV3();

    // Вперёд 3 оборота со скоростью 50.
    RotateMotor(MOTOR_PORT, SPEED, DEGREES);

    // Пауза 1 секунда.
    Wait(1000);

    // Назад 3 оборота.
    RotateMotor(MOTOR_PORT, SPEED, -DEGREES);

    FreeEV3();
    return 0;
}

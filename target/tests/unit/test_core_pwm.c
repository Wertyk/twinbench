#include "tb_core_fake.h"

static void test_setup_and_duty_for_every_pin(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        fake.frame_count = 0;
        TB_CHECK_EQ_U(tb_pwm_duty(fake.core, pin, 0), TB_ENOENT);
        TB_CHECK_EQ_U(tb_pwm_setup(fake.core, pin, TB_PWM_RANGE, UINT32_MAX, TB_PWM_MODE_BALANCED), TB_OK);
        expect_pwm(&fake.frames[0], pin, 0, UINT32_MAX, TB_PWM_MODE_BALANCED, fake.now);
        TB_CHECK_EQ_U(tb_pwm_duty(fake.core, pin, TB_PWM_RANGE), TB_OK);
        expect_pwm(&fake.frames[1], pin, TB_PWM_RANGE, UINT32_MAX, TB_PWM_MODE_BALANCED, fake.now);
        TB_CHECK_EQ_U(tb_pwm_duty(fake.core, pin, 0), TB_OK);
        expect_pwm(&fake.frames[2], pin, 0, UINT32_MAX, TB_PWM_MODE_BALANCED, fake.now);
        TB_CHECK_EQ_U(tb_pwm_setup(fake.core, pin, TB_PWM_RANGE, 1, TB_PWM_MODE_MS), TB_OK);
        expect_pwm(&fake.frames[3], pin, 0, 1, TB_PWM_MODE_MS, fake.now);
        TB_CHECK_EQ_U(fake.frame_count, 4);
    }
}

static void test_official_servo_and_motor_command_order(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    /* servo.c uses GPIO18 at 50 Hz; the client wrapper sends range 1024. */
    tb_gpio_command_t setup = {.kind = TB_GPIO_PWM_SETUP, .pin = 18,
        .argument.pwm_setup = {.range = TB_PWM_RANGE, .frequency_hz = 50, .mode = TB_PWM_MODE_MS}};
    tb_gpio_result_t result = {99};
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &setup, &result), TB_OK);
    TB_CHECK_EQ_U(result.value, 0);
    tb_gpio_command_t duty = {.kind = TB_GPIO_PWM_DUTY, .pin = 18, .argument.duty = 25};
    /* The wrapper truncates 2.5 * 1024 / 100 to 25. */
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &duty, &result), TB_OK);
    expect_pwm(&fake.frames[0], 18, 0, 50, TB_PWM_MODE_MS, fake.now);
    expect_pwm(&fake.frames[1], 18, 25, 50, TB_PWM_MODE_MS, fake.now);
    /* motor-controller configures OUTPUT, then PWM at 1000 Hz, then duty 0. */
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 18, TB_SELECT_OUTPUT);
    setup.argument.pwm_setup.frequency_hz = 1000;
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &setup, &result), TB_OK);
    duty.argument.duty = 0;
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &duty, &result), TB_OK);
    expect_gpio(&fake.frames[2], 18, 0, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    expect_pwm(&fake.frames[3], 18, 0, 1000, TB_PWM_MODE_MS, fake.now);
    expect_pwm(&fake.frames[4], 18, 0, 1000, TB_PWM_MODE_MS, fake.now);
    TB_CHECK_EQ_U(fake.frame_count, 5);
}

static void test_invalid_pwm_preserves_configuration(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 0, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 0, 512), TB_OK);
    fake.frame_count = 0;
    TB_CHECK_EQ_U(tb_pwm_setup(NULL, 0, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, TB_GPIO_COUNT, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 0, 0, 50, TB_PWM_MODE_MS), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 0, TB_PWM_RANGE - 1, 50, TB_PWM_MODE_MS), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 0, TB_PWM_RANGE, 0, TB_PWM_MODE_MS), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 0, TB_PWM_RANGE, 50, 0), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 0, TB_PWM_RANGE, 50, TB_PWM_MODE_BALANCED + 1), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_duty(NULL, 0, 0), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, TB_GPIO_COUNT, 0), TB_EINVAL);
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 0, TB_PWM_RANGE + 1), TB_EINVAL);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    tb_link_session_reset(fake.core);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frame_count, 30);
    expect_pwm(&fake.frames[29], 0, 512, 50, TB_PWM_MODE_MS, fake.now);
}

int main(void) {
    test_setup_and_duty_for_every_pin();
    test_official_servo_and_motor_command_order();
    test_invalid_pwm_preserves_configuration();
    return tb_test_result();
}

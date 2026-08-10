idf_component_register(
    SRCS "main.c" "board_m5stack_tab5.c"
    INCLUDE_DIRS "."
    REQUIRES
        esp_lcd_st7123
        esp_mm
        esp_hw_support
        nvs_flash
        esp_wifi
        esp_event
        esp_netif
        espressif__esp_hosted
        espressif__esp_wifi_remote
        driver
        esp_driver_jpeg
        esp_driver_ppa
        esp_timer
        lwip
)

# Required CMake Version
cmake_minimum_required(VERSION 3.16)

# List defaults explicitly; IDF drops the automatic fallback otherwise
list(APPEND SDKCONFIG_DEFAULTS "sdkconfig.defaults")

include($ENV{IDF_PATH}/tools/cmake/project.cmake)

project(tab5_pc_monitor_wifi)

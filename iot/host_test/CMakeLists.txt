cmake_minimum_required(VERSION 3.16)
project(lumigrid_host_test CXX)
set(CMAKE_CXX_STANDARD 17)
add_executable(test_logic test_logic.cpp ../lumigrid_node/logic.cpp)
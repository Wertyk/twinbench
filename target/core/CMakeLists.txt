add_library(tb_core STATIC
  src/tb_version.c
  src/link_codec.c
  src/tb_core.c
  src/hcsr04.c
)
target_include_directories(tb_core PUBLIC include)
target_compile_options(tb_core PRIVATE ${TB_WARNINGS} -fno-strict-aliasing)

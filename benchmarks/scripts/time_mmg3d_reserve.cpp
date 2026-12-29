// Compare the MMG 5.8 default reserve to a smaller initial allocation.
// Both variants restore the same default memory budget before adaptation.
#include <mmg/mmg3d/libmmg3d.h>
#include <sys/resource.h>

#include <chrono>
#include <cmath>
#include <cstdio>
#include <stdexcept>
#include <string>

using Clock = std::chrono::steady_clock;

static long faults() {
  rusage usage{};
  getrusage(RUSAGE_SELF, &usage);
  return usage.ru_minflt;
}

static void require(int ok) {
  if (!ok)
    throw std::runtime_error("MMG3D call failed");
}

int main(int argc, char **argv) try {
  if (argc != 4) {
    std::fprintf(stderr, "usage: reserve INITIAL_MIB HMAX OUTPUT.meshb\n");
    return 2;
  }
  const int initial_mib = std::stoi(argv[1]);
  const double hmax = std::stod(argv[2]);
  if (initial_mib < 0 || !std::isfinite(hmax) || hmax <= 0)
    throw std::invalid_argument(
        "expected nonnegative INITIAL_MIB and positive HMAX");
  double points[] = {0, 0, 0, 1, 0, 0, 1, 1, 0, 0, 1, 0,
                     0, 0, 1, 1, 0, 1, 1, 1, 1, 0, 1, 1};
  MMG5_int tets[] = {1, 2, 4, 5, 2, 3, 4, 7, 2, 5,
                     6, 7, 4, 5, 7, 8, 2, 4, 5, 7};
  MMG5_pMesh mesh = nullptr;
  MMG5_pSol met = nullptr;
  const auto initial_faults = faults();
  const auto start = Clock::now();
  require(MMG3D_Init_mesh(MMG5_ARG_start, MMG5_ARG_ppMesh, &mesh,
                          MMG5_ARG_ppMet, &met, MMG5_ARG_end));
  const auto budget = mesh->memMax;
  if (initial_mib)
    require(MMG3D_Set_iparameter(mesh, met, MMG3D_IPARAM_mem, initial_mib));
  require(MMG3D_Set_meshSize(mesh, 8, 5, 0, 0, 0, 0));
  MMG3D_Init_parameters(mesh);
  if (mesh->memMax != budget)
    throw std::runtime_error("memory budget changed");
  require(MMG3D_Set_vertices(mesh, points, nullptr));
  require(MMG3D_Set_tetrahedra(mesh, tets, nullptr));
  const auto constructed = Clock::now();
  const long minor = faults() - initial_faults;
  const auto npmax = mesh->npmax, nemax = mesh->nemax;
  require(MMG3D_Set_iparameter(mesh, met, MMG3D_IPARAM_verbose, -1));
  require(MMG3D_Set_dparameter(mesh, met, MMG3D_DPARAM_hmax, hmax));
  require(MMG3D_mmg3dlib(mesh, met) == MMG5_SUCCESS);
  const auto finish = Clock::now();
  require(MMG3D_saveMesh(mesh, argv[3]));
  using ms = std::chrono::duration<double, std::milli>;
  std::printf("%d %g %d %d %ld %.4f %.4f %.4f %d %d\n", initial_mib, hmax,
              int(npmax), int(nemax), minor, ms(constructed - start).count(),
              ms(finish - constructed).count(), ms(finish - start).count(),
              int(mesh->np), int(mesh->ne));
  require(MMG3D_Free_all(MMG5_ARG_start, MMG5_ARG_ppMesh, &mesh, MMG5_ARG_ppMet,
                         &met, MMG5_ARG_end));
  return 0;
} catch (const std::exception &error) {
  std::fprintf(stderr, "%s\n", error.what());
  return 1;
}

#include <windows.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Microsoft uses two doubles for both _Dcomplex and _Lcomplex on x64. */
typedef struct { double real, imag; } double_complex;
typedef struct { float real, imag; } float_complex;

typedef enum { SCALAR, UNARY, BINARY, BUILD, FLOAT_SCALE } operation;

struct test_case
{
    const char *name;
    operation kind;
    double_complex input, second, expected;
};

static const double pi = 3.14159265358979323846;

/* These entries exercise each ABI separately. Use the same input and expected
 * values for the three precisions. */
#define VARIANTS(name, kind, x, y, a, b, r, i) \
    { #name,      kind, {x, y}, {a, b}, {r, i} }, \
    { #name "f",  kind, {x, y}, {a, b}, {r, i} }, \
    { #name "l",  kind, {x, y}, {a, b}, {r, i} }

static const struct test_case cases[] = {
    VARIANTS(cabs, SCALAR, 3, 4, 0, 0, 5, 0),
    VARIANTS(carg, SCALAR, 0, 1, 0, 0, pi / 2, 0),
    VARIANTS(ccos, UNARY, 0, 1, 0, 0, 1.5430806348152438, 0),
    VARIANTS(cexp, UNARY, 0, pi, 0, 0, -1, 0),
    VARIANTS(cimag, SCALAR, 3, 4, 0, 0, 4, 0),
    VARIANTS(clog, UNARY, 0, 1, 0, 0, 0, pi / 2),
    VARIANTS(cpow, BINARY, 1, 1, 2, 0, 0, 2),
    VARIANTS(cproj, UNARY, 3, 4, 0, 0, 3, 4),
    VARIANTS(creal, SCALAR, 3, 4, 0, 0, 3, 0),
    VARIANTS(csin, UNARY, 0, 1, 0, 0, 0, 1.1752011936438014),
    VARIANTS(csqrt, UNARY, 3, 4, 0, 0, 2, 1),
    { "_Cbuild", BUILD, {3, 4}, {0, 0}, {3, 4} },
    { "_FCbuild", BUILD, {3, 4}, {0, 0}, {3, 4} },
    { "_LCbuild", BUILD, {3, 4}, {0, 0}, {3, 4} },
    { "_FCmulcc", BINARY, {3, 4}, {1, 2}, {-5, 10} },
    { "_FCmulcr", FLOAT_SCALE, {3, 4}, {2, 0}, {6, 8} },
};

static LONG CALLBACK handle_stub(EXCEPTION_POINTERS *exception)
{
    if (exception->ExceptionRecord->ExceptionCode == (DWORD)0x80000100)
    {
        puts("STUB");
        fflush(stdout);
        ExitProcess(10);
    }
    return EXCEPTION_CONTINUE_SEARCH;
}

static double_complex call_float(FARPROC procedure, const struct test_case *test)
{
    float_complex x = {test->input.real, test->input.imag};
    float_complex y = {test->second.real, test->second.imag};
    float_complex result;

    switch (test->kind)
    {
        case SCALAR:
            result = (float_complex){((float (*)(float_complex))procedure)(x), 0};
            break;
        case UNARY:
            result = ((float_complex (*)(float_complex))procedure)(x);
            break;
        case BINARY:
            result = ((float_complex (*)(float_complex, float_complex))procedure)(x, y);
            break;
        case BUILD:
            result = ((float_complex (*)(float, float))procedure)(x.real, x.imag);
            break;
        case FLOAT_SCALE:
            result = ((float_complex (*)(float_complex, float))procedure)(x, y.real);
            break;
        default:
            abort();
    }
    return (double_complex){result.real, result.imag};
}

static double_complex call_double(FARPROC procedure, const struct test_case *test)
{
    double_complex x = test->input;

    switch (test->kind)
    {
        case SCALAR:
            return (double_complex){((double (*)(double_complex))procedure)(x), 0};
        case UNARY:
            return ((double_complex (*)(double_complex))procedure)(x);
        case BINARY:
            return ((double_complex (*)(double_complex, double_complex))procedure)(x, test->second);
        case BUILD:
            return ((double_complex (*)(double, double))procedure)(x.real, x.imag);
        default:
            abort();
    }
}

int main(int argc, char **argv)
{
    const struct test_case *test = NULL;
    double_complex result;
    HMODULE crt;
    FARPROC procedure;
    int use_float;
    double tolerance;

    if (argc != 2) return 2;
    for (size_t i = 0; i < sizeof(cases) / sizeof(*cases); i++)
        if (!strcmp(cases[i].name, argv[1])) test = &cases[i];

    if (!test || !AddVectoredExceptionHandler(1, handle_stub)) return 2;
    crt = LoadLibraryA("ucrtbase.dll");
    procedure = crt ? GetProcAddress(crt, argv[1]) : NULL;
    if (!procedure) return 3;
    use_float = !strncmp(test->name, "_FC", 3)
             || test->name[strlen(test->name) - 1] == 'f';
    tolerance = use_float ? 1e-6 : 1e-12;
    result = use_float ? call_float(procedure, test) : call_double(procedure, test);
    printf("VALUE %.17g %.17g\n", result.real, result.imag);
    return !(fabs(result.real - test->expected.real) <= tolerance &&
             fabs(result.imag - test->expected.imag) <= tolerance);
}
